"""Pin for AUDIT-VAR-CLI-COIN-EXECUTE-LOCAL-NO-CLAIM-CAS-1 (#4390).

The local-genesis-key ``coin-requests execute`` path used to sign and POST
with no claim marker at all: two concurrent executes both passed the
``transaction_hash IS NULL`` read and both paid, and an ambiguous submit
(timeout after the node accepted) left the row executable so a retry paid
again. The hub's ``/execute`` has taken a ``claiming:<iso>:nonce=N`` CAS
claim for exactly this; the CLI now takes the same claim before submit,
persists the signed envelope with it, keeps the claim on ambiguous
outcomes for reconcile, and releases it only on a definite refusal.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest
from click.testing import CliRunner

pytest.importorskip("click")

from aitbc.db import agent_db  # noqa: E402
from aitbc.models import CoinRequest, CoinRequestStatus  # noqa: E402
from aitbc_cli.commands import coin_requests as cr  # noqa: E402

REQUEST_ID = "req-4390"
TX_HASH = "0x" + "ab" * 32


class _FakeTxService:
    """Enough of TransactionService for the local execute path."""

    instances = []
    barrier = None  # set by the concurrency test
    sign_calls = 0

    def __init__(self):
        self.genesis_private_key = "0x" + "11" * 32
        self.genesis_address = "0xGenEsis"
        self.rpc_url = "http://chain.test"
        _FakeTxService.instances.append(self)

    def get_balance(self, address):
        return 10**24

    def generate_signed_transaction(self, to_address, amount, fee):
        _FakeTxService.sign_calls += 1
        if _FakeTxService.barrier is not None:
            _FakeTxService.barrier.wait(timeout=10)
        return {"to": to_address, "amount": amount, "fee": fee, "nonce": _FakeTxService.sign_calls}


class _FakeHTTP:
    """Stands in for AITBCHTTPClient; `post` behaviour is per-test."""

    behaviour = staticmethod(lambda *a, **k: {"transaction_hash": TX_HASH})
    posts = []

    def __init__(self, base_url=None, timeout=None):
        pass

    def post(self, path, json=None):
        type(self).posts.append((path, json))
        return type(self).behaviour(path, json)


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "coin_requests.db"))
    monkeypatch.setattr(agent_db, "_engine", None)
    monkeypatch.setattr(agent_db, "_SessionLocal", None)
    agent_db.init_db()

    now = datetime.now(UTC).replace(tzinfo=None)
    with agent_db.get_db_session() as session:
        session.add(
            CoinRequest(
                id=REQUEST_ID,
                sender="agent-alpha",
                recipient="hub-coordinator",
                amount=100,
                wallet_address="0xe0383C465aF763F2489B61Ec169bB06E485DAB95",
                status=CoinRequestStatus.APPROVED,
                approval_mode="manual",
                approved_by="cli",
                created_at=now,
                expires_at=now + timedelta(days=1),
            )
        )
    _FakeTxService.instances = []
    _FakeTxService.sign_calls = 0
    _FakeTxService.barrier = None
    _FakeHTTP.posts = []
    yield
    agent_db._engine = None
    agent_db._SessionLocal = None


def _row():
    with agent_db.get_db_session() as session:
        return session.query(CoinRequest).filter(CoinRequest.id == REQUEST_ID).first()


def _execute():
    # catch_exceptions default (True): abort() raises CLIError, which main()
    # would normally catch — invoking the group directly must capture it.
    return CliRunner().invoke(cr.coin_requests, ["execute", "--request-id", REQUEST_ID, "--yes"])


@pytest.fixture
def wired(monkeypatch):
    """Real sqlite DB + fake tx service + fake HTTP; notifications muted."""
    monkeypatch.setattr(cr, "TransactionService", _FakeTxService)
    monkeypatch.setattr("aitbc_cli.utils.http_client.AITBCHTTPClient", _FakeHTTP)
    monkeypatch.setattr(cr, "send_agent_notification", lambda *a, **k: None)


def test_success_records_hash_and_releases_claim(db, wired) -> None:
    result = _execute()
    assert result.exit_code == 0, result.output
    row = _row()
    assert row.transaction_hash == TX_HASH
    assert row.status == CoinRequestStatus.APPROVED
    assert len(_FakeHTTP.posts) == 1


def test_ambiguous_submit_keeps_claim_and_envelope(db, wired, monkeypatch) -> None:
    """Timeout-after-accept: the claim and signed envelope stay for reconcile —
    the row must NOT become executable again (the old PENDING flip paid twice)."""
    from aitbc.exceptions import AmbiguousRequestError

    def _timeout(path, json):
        raise AmbiguousRequestError("read timed out")

    monkeypatch.setattr(_FakeHTTP, "behaviour", staticmethod(_timeout))

    result = _execute()
    assert result.exit_code != 0
    row = _row()
    assert row.transaction_hash is not None
    assert row.transaction_hash.startswith("claiming:")
    assert ":nonce=" in row.transaction_hash
    assert row.signed_transaction is not None
    assert "req-4390" not in (row.signed_transaction or "")  # envelope is the tx, not prose
    assert "reconcile" in (row.audit_log or "")

    # A retry must refuse at the load gate — no second signature, no second POST.
    posts_before = len(_FakeHTTP.posts)
    retry = _execute()
    assert retry.exit_code != 0
    assert "claim" in retry.output.lower()
    assert len(_FakeHTTP.posts) == posts_before
    assert _FakeTxService.sign_calls == 1


def test_no_hash_response_keeps_claim(db, wired, monkeypatch) -> None:
    """A 200 without a hash is ambiguous too — same kept-claim outcome."""
    monkeypatch.setattr(_FakeHTTP, "behaviour", staticmethod(lambda *a, **k: {}))
    result = _execute()
    assert result.exit_code != 0
    row = _row()
    assert (row.transaction_hash or "").startswith("claiming:")


def test_definite_refusal_releases_claim(db, wired, monkeypatch) -> None:
    """A proven pre-accept failure (non-ambiguous error) releases the claim —
    the request stays payable instead of stranding behind a dead marker."""
    from aitbc.exceptions import NetworkError

    def _refused(path, json):
        raise NetworkError("connection refused")

    monkeypatch.setattr(_FakeHTTP, "behaviour", staticmethod(_refused))
    result = _execute()
    assert result.exit_code != 0
    row = _row()
    assert row.transaction_hash is None
    assert row.status == CoinRequestStatus.APPROVED
    assert row.signed_transaction is None


def test_concurrent_executes_single_payout(db, wired) -> None:
    """Two executes racing the same row: the CAS admits exactly one submit."""
    _FakeTxService.barrier = threading.Barrier(2)
    results = []

    def _run():
        results.append(_execute())

    threads = [threading.Thread(target=_run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert all(not t.is_alive() for t in threads)
    assert len(_FakeHTTP.posts) == 1, f"expected exactly one submit, got {len(_FakeHTTP.posts)}"
    row = _row()
    assert row.transaction_hash == TX_HASH
    losers = [r for r in results if r.exit_code != 0]
    assert len(losers) == 1
    # abort() raises CLIError — its message lands in result.exception, not
    # result.output (which stays empty). Inspect both.
    loser_text = f"{losers[0].output}\n{losers[0].exception or ''}".lower()
    assert "claim" in loser_text or "executed" in loser_text
