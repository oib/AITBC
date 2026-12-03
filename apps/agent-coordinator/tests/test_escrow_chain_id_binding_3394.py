"""#3394 (AUDIT-AC-MONEY-CALLER-CHAIN-ID-UNVALIDATED-1): caller-chosen escrow
``chain_id`` was never validated and never sent to chain create.

``/rpc/escrow/create`` always settles on the escrow node's *primary* chain
(``_chain_id()`` — the route takes no ``chain_id``), while the coordinator
stored whatever ``request.chain_id`` the caller sent. Every later probe —
terminal-settle demotion, expire-sweep refund, ``/complete`` attestation —
then queried the wrong chain: sealed settles read as absent, refunds
looped, and attestation verified 503 forever.

Fix: at submit, a payment that can produce an on-chain lock resolves its
``chain_id`` against the node's public ``/proposer`` answer — an explicit
mismatch is refused (400), an omitted one adopts the served chain instead
of a possibly-stale ``DEFAULT_CHAIN_ID`` — and the resolved value is sent
on the create body so lock and probes can never diverge.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from aitbc.crypto import PaymentEscrow  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.config import settings  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402
from agent_app.services.chain_escrow import (  # noqa: E402
    ChainEscrowClient,
    EscrowRPCError,
    make_lock_submitter,
)

NODE_CHAIN = "ait-hub"


class _NodeRPC:
    """``state.escrow_rpc`` stand-in: ``/proposer`` chain info + create capture."""

    def __init__(self, chain_id: str = NODE_CHAIN, fail: bool = False):
        self.chain_id = chain_id
        self.fail = fail
        self.create_calls: list[dict] = []

    def node_chain_info(self) -> dict:
        if self.fail:
            raise EscrowRPCError("escrow RPC /proposer unreachable")
        return {"chain_id": self.chain_id, "supported_chains": [self.chain_id]}

    def create(self, **kwargs):
        self.create_calls.append(kwargs)
        return {"lock_tx_hash": "0x" + "ab" * 32, "contract_id": "ctr-3394"}


@pytest.fixture
def env(monkeypatch):
    escrow = PaymentEscrow()
    distributor = MagicMock()
    distributor.submit_task = AsyncMock(return_value=True)
    rpc = _NodeRPC()
    monkeypatch.setattr(state, "payment_escrow", escrow)
    monkeypatch.setattr(state, "task_distributor", distributor)
    monkeypatch.setattr(state, "escrow_rpc", rpc)
    monkeypatch.setattr(state, "load_balancer", None)
    monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    client = TestClient(app)
    return client, escrow, distributor, rpc


def _submit(client, task_id: str, *, chain_id=None, lock=True):
    payment = {
        "requester": "0xBuyer",
        "agent": "0xAgent",
        "amount": 100,
        "timeout_seconds": 3600,
    }
    if lock:
        payment["lock_tx"] = {"nonce": 1}
        payment["lock_signature"] = "0xsig"
    body = {
        "task_data": {"task_id": task_id, "task_type": "test"},
        "payment": payment,
    }
    if chain_id is not None:
        body["chain_id"] = chain_id
    return client.post("/v1/tasks/submit", json=body)


class TestSubmitChainBinding:
    def test_explicit_wrong_chain_id_rejected(self, env):
        """A caller chain_id that is not the served chain must be refused —
        unfixed it was stored verbatim and every probe went to the wrong chain."""
        client, escrow, distributor, _rpc = env
        resp = _submit(client, "atask_wrong_chain", chain_id="bogus-chain")
        assert resp.status_code == 400, resp.text
        distributor.submit_task.assert_not_called()
        assert escrow.get_escrow_for_task("atask_wrong_chain") is None

    def test_omitted_chain_id_adopts_served_chain(self, env, monkeypatch):
        """No caller chain_id → the row stores the node's served chain, not a
        possibly-stale DEFAULT_CHAIN_ID."""
        monkeypatch.setattr(settings, "default_chain_id", "stale-default")
        client, escrow, distributor, _rpc = env
        resp = _submit(client, "atask_omit_chain")
        assert resp.status_code == 200, resp.text
        assert resp.json()["chain_id"] == NODE_CHAIN
        entry = escrow.get_escrow_for_task("atask_omit_chain")
        assert entry is not None and entry.chain_id == NODE_CHAIN
        _, kwargs = distributor.submit_task.call_args
        assert kwargs["chain_id"] == NODE_CHAIN

    def test_explicit_matching_chain_id_accepted(self, env):
        """Guard: an explicit chain_id equal to the served chain still submits."""
        client, escrow, _d, _r = env
        resp = _submit(client, "atask_right_chain", chain_id=NODE_CHAIN)
        assert resp.status_code == 200, resp.text
        entry = escrow.get_escrow_for_task("atask_right_chain")
        assert entry is not None and entry.chain_id == NODE_CHAIN

    def test_node_chain_unverifiable_refuses_submit(self, env, monkeypatch):
        """When the node's chain cannot be verified the paid lock must not be
        submitted blind — 503, no escrow row."""
        client, escrow, distributor, rpc = env
        rpc.fail = True
        resp = _submit(client, "atask_no_chain_info")
        assert resp.status_code == 503, resp.text
        distributor.submit_task.assert_not_called()
        assert escrow.get_escrow_for_task("atask_no_chain_info") is None

    def test_bookkeeping_payment_skips_chain_probe(self, env):
        """Guard: a payment with no lock material never anchors on-chain, so
        the (possibly bogus) caller chain_id is bookkeeping-only and submit
        proceeds without consulting /proposer."""
        client, escrow, _d, rpc = env
        rpc.fail = True  # probe would 503 if consulted
        resp = _submit(client, "atask_bookkeeping", chain_id="bogus-chain", lock=False)
        assert resp.status_code == 200, resp.text
        entry = escrow.get_escrow_for_task("atask_bookkeeping")
        assert entry is not None


class TestCreateCarriesChainId:
    def test_create_body_includes_chain_id(self):
        """``ChainEscrowClient.create`` must send ``chain_id`` so the lock and
        every later probe address the same chain the row was validated against."""
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            seen.update(json.loads(request.content))
            return httpx.Response(200, json={"lock_tx_hash": "0x" + "cd" * 32, "contract_id": "c1"})

        client = ChainEscrowClient("http://escrow.test", transport=httpx.MockTransport(handler))
        result = client.create(
            job_id="t1",
            buyer="0xB",
            provider="0xA",
            amount_units=100,
            lock_tx={"nonce": 1},
            lock_signature="0xsig",
            chain_id=NODE_CHAIN,
        )
        assert result["lock_tx_hash"] == "0x" + "cd" * 32
        assert seen.get("chain_id") == NODE_CHAIN

    def test_lock_submitter_forwards_entry_chain_id(self):
        """``make_lock_submitter._submit`` receives the entry's chain_id from
        ``PaymentEscrow.lock`` and must forward it into ``client.create``."""
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            seen.update(json.loads(request.content))
            return httpx.Response(200, json={"lock_tx_hash": "0x" + "ef" * 32, "contract_id": "c2"})

        client = ChainEscrowClient("http://escrow.test", transport=httpx.MockTransport(handler))
        submitter = make_lock_submitter(client, "t2", {"nonce": 1}, "0xsig")
        submitter(NODE_CHAIN, "0xB", "0xA", 100)
        assert seen.get("chain_id") == NODE_CHAIN


class TestNodeChainInfoPath:
    """#3929: the escrow node's chain-info route lives under /rpc — a bare
    ``GET /proposer`` 404s on blockchain-rpc (live S54 failure 2026-12-03)."""

    def test_node_chain_info_hits_rpc_proposer(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["path"] = request.url.path
            return httpx.Response(200, json={"chain_id": NODE_CHAIN, "supported_chains": [NODE_CHAIN]})

        client = ChainEscrowClient("http://escrow.test", transport=httpx.MockTransport(handler))
        info = client.node_chain_info()
        assert seen["path"] == "/rpc/proposer"
        assert info["chain_id"] == NODE_CHAIN
