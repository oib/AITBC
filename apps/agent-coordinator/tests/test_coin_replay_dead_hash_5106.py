"""#5106 pins — a repeated execute never reports success for a dead hash.

The audit repro: a faucet grant counts as paid as soon as the node takes
the transaction into its pool. If the tx is dropped later, the row still
shows the hash and a repeated ``/execute`` answers ``success: true,
already_executed: true`` with that dead hash — the agent never gets the
coins and nothing corrects the row by itself. ``_replay_response`` looked
at the chain only for a ``claiming:`` marker; any other stored hash was
returned as final.

The fix: before replaying a plain stored hash, probe the node's
``/rpc/transaction/{hash}`` — the endpoint whose 404 is a *proven*
absence across both the sealed table and the mempool (#3026). Found →
the replay is legitimate. Proven absent (or sealed *rejected* — the
value never moved) → the replay reports the loss instead of success and
the row keeps its hash for the operator's reconcile/reopen step. A
failed probe is never proof of life: unknown answers fail closed.

Done when (byte-for-byte): a repeated execute never reports success for
a hash that the chain does not have.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from aitbc.models import CoinRequestStatus  # noqa: E402

from .conftest import (  # noqa: E402
    API_KEY,
    PAYOUT,
    FakeHttpClient,
    store_request,
)

DEAD_HASH = "0x" + "de" * 32
WALLET = "0xf3290d4F0D96a2Dd231C44362c57d5ad0AF0A281"
APPROVED = {"id": "req-dead", "amount": PAYOUT, "wallet_address": WALLET}


class _ProbeResponse:
    def __init__(self, status_code: int, record: dict | None = None):
        self.status_code = status_code
        self._record = record or {}

    def json(self):
        return self._record


class _ProbeSession:
    """Answers the by-hash probe from a test-controlled chain state."""

    chain: dict[str, dict] = {}
    fail_transport = False

    def get(self, url: str, timeout=None, **_kw):
        if type(self).fail_transport:
            raise ConnectionError("node unreachable")
        tx_hash = url.rsplit("/", 1)[-1]
        record = type(self).chain.get(tx_hash)
        if record is None:
            return _ProbeResponse(404)
        return _ProbeResponse(200, record)


class _ProbeHttpClient(FakeHttpClient):
    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.session = _ProbeSession()


@pytest.fixture
def client(bare_client, monkeypatch):
    _ProbeSession.chain.clear()
    _ProbeSession.fail_transport = False
    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _ProbeHttpClient, raising=False)
    from aitbc.db import agent_db

    with agent_db.get_db_session() as session:
        store_request(session, APPROVED, CoinRequestStatus.APPROVED)
    return bare_client


def _mark_executed(tx_hash: str = DEAD_HASH) -> None:
    from aitbc.db import agent_db
    from aitbc.models import CoinRequest

    with agent_db.get_db_session() as session:
        session.query(CoinRequest).filter(CoinRequest.id == APPROVED["id"]).update({"transaction_hash": tx_hash})


def _execute(client):
    body = {
        "request_id": APPROVED["id"],
        "sender": "agent-under-test",
        "amount": APPROVED["amount"],
        "wallet_address": WALLET,
        "approved_by": "cli",
    }
    return client.post("/api/v1/agent/coin-requests/execute", json=body, headers={"x-api-key": API_KEY})


class TestDeadHashNeverReportsSuccess:
    """ATTACK — the audit's done-when, byte-for-byte."""

    def test_dropped_hash_replay_never_reports_success(self, client) -> None:
        """The audit repro: grant executed, then a chain and pool that know
        nothing about the hash — the repeated execute must not answer
        success:true already_executed:true with the dead hash."""
        _mark_executed()
        # chain knows nothing about DEAD_HASH (404 on the probe)

        resp = _execute(client)

        assert resp.status_code != 200 or not resp.json().get("success"), resp.json()
        assert not (resp.status_code == 200 and resp.json().get("already_executed")), resp.json()

    def test_dropped_hash_reports_lost_for_operator(self, client) -> None:
        """The loss is reported as such — the row keeps its hash and the
        operator's reconcile/reopen step stays the resolution path."""
        _mark_executed()

        resp = _execute(client)

        assert resp.status_code == 409
        detail = resp.json().get("detail", "")
        assert DEAD_HASH in detail
        assert "reconcile" in detail or "reopen" in detail or "lost" in detail.lower()

    def test_rejected_hash_is_lost_not_success(self, client) -> None:
        """A sealed-but-rejected row means the value never moved — the chain
        'has' the hash only as a corpse, and a replay must not celebrate it."""
        _mark_executed()
        _ProbeSession.chain[DEAD_HASH] = {"tx_hash": DEAD_HASH, "status": "rejected"}

        resp = _execute(client)

        assert resp.status_code != 200 or not resp.json().get("success"), resp.json()

    def test_probe_failure_never_proves_life(self, client) -> None:
        """An unreadable chain is not proof the hash lives — fail closed,
        report nothing as success."""
        _mark_executed()
        _ProbeSession.fail_transport = True

        resp = _execute(client)

        assert resp.status_code != 200 or not resp.json().get("success"), resp.json()

    def test_lost_replay_signs_nothing(self, client) -> None:
        """Money safety: the lost-report path never signs a second payment —
        the operator's reopen decision comes first."""
        from .conftest import FakeTransactionService

        _mark_executed()

        _execute(client)

        for svc in FakeTransactionService.instances:
            assert svc.signed == []


class TestLiveHashReplayUnchanged:
    """CONTROL — a hash the chain really has still replays as success."""

    def test_mempool_hash_replays_success(self, client) -> None:
        _mark_executed()
        _ProbeSession.chain[DEAD_HASH] = {"tx_hash": DEAD_HASH, "status": "pending"}

        resp = _execute(client)

        assert resp.status_code == 200, resp.json()
        assert resp.json()["success"] is True
        assert resp.json()["already_executed"] is True
        assert resp.json()["tx_hash"] == DEAD_HASH

    def test_sealed_hash_replays_success(self, client) -> None:
        _mark_executed()
        _ProbeSession.chain[DEAD_HASH] = {"tx_hash": DEAD_HASH, "status": "confirmed", "block_height": 12}

        resp = _execute(client)

        assert resp.status_code == 200, resp.json()
        assert resp.json()["success"] is True
        assert resp.json()["already_executed"] is True

    def test_first_execute_is_the_normal_case(self, client) -> None:
        """The audit's control: the first execute in the same harness is the
        normal case — signs once, stores the hash, reports success."""
        from .conftest import FakeTransactionService

        resp = _execute(client)

        assert resp.status_code == 200, resp.json()
        assert resp.json()["success"] is True
        signed = [p for svc in FakeTransactionService.instances for p in svc.signed]
        assert len(signed) == 1
