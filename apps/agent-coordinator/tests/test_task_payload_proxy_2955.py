"""#2955/#3389: GET /v1/tasks/{task_id}/payload — party-scoped payload proxy.

The proxy serves only the CID carried by the buyer-signed sealed ESCROW_LOCK.
Caller-controlled ``task_data`` and legacy escrow metadata are not proxy
authority; streaming itself is async and byte-capped.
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

from aitbc.crypto.payment_escrow import EscrowStatus, PaymentEscrow  # noqa: E402

from agent_app.config import settings  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402

LOCK_TX = "0x" + "ab" * 32
PAYLOAD_REF = "QmTestPayload"


class FakeEscrowRPC:
    def __init__(self, *, sealed: bool = True, lock_payload: dict | None = None):
        self.sealed = sealed
        self.lock_payload = {"payload_ref": PAYLOAD_REF} if lock_payload is None else lock_payload
        self.status_calls = 0

    def create(self, **_kwargs) -> dict:
        return {"lock_tx_hash": LOCK_TX, "contract_id": "contract-1"}

    def node_chain_info(self) -> dict:
        # #3394: submit validates the caller chain against the served chain.
        return {"chain_id": settings.default_chain_id, "supported_chains": [settings.default_chain_id]}

    async def transaction_status_async(self, tx_hash, chain_id=None):
        self.status_calls += 1
        if not self.sealed:
            return {"status": "pending", "state": "pending"}
        return {"status": "confirmed", "block_height": 123, "payload": self.lock_payload}


@pytest.fixture
def client(monkeypatch):
    fake_state = MagicMock()
    fake_state.task_distributor = MagicMock()
    fake_state.task_distributor.submit_task = AsyncMock(return_value=True)
    fake_state.payment_escrow = PaymentEscrow()
    fake_state.escrow_rpc = FakeEscrowRPC()
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    monkeypatch.setattr(tasks_router, "state", fake_state)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
    return TestClient(app), fake_state


def _submission(task_id: str, payload_ref: str | None = PAYLOAD_REF, *, signed: bool = False) -> dict:
    task_data: dict = {"task_id": task_id}
    if payload_ref is not None:
        task_data["payload_ref"] = payload_ref
    payment = {"requester": "0xBuyer", "agent": "0xAgent", "amount": 100}
    if signed:
        payment["lock_tx"] = {"type": "ESCROW_LOCK", "payload": {"payload_ref": payload_ref}}
        payment["lock_signature"] = "0xsig"
    return {"task_data": task_data, "payment": payment}


def _mk_entry(fake_state, task_id: str, *, chain_locked: bool = True, legacy_ref: str | None = None):
    entry = fake_state.payment_escrow.create_escrow(
        task_id=task_id,
        chain_id="test-chain",
        requester="0xBuyer",
        agent="0xAgent",
        amount=100,
        fee=0,
        timeout=3600.0,
    )
    if chain_locked:
        fake_state.payment_escrow.lock(entry.escrow_id, submitter=lambda *_: LOCK_TX)
    if legacy_ref is not None:
        entry.metadata["payload_ref"] = legacy_ref
        fake_state.payment_escrow.persist_entry(entry)
    return entry


def _install_fake_ipfs(monkeypatch, cat_content: bytes = b"payload-bytes", cat_status: int = 200, dag_size: int | None = None):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path.endswith("/dag/stat"):
            text = f'{{"TotalSize": {dag_size}}}\n' if dag_size is not None else ""
            return httpx.Response(200, text=text)
        if cat_status != 200:
            return httpx.Response(cat_status, content=b"cat-error")
        return httpx.Response(200, content=cat_content)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(tasks_router, "_payload_proxy_client", lambda: httpx.AsyncClient(transport=transport))
    return calls


class TestSubmitDoesNotCopyUnsignedPayloadRef:
    def test_task_data_payload_ref_is_not_escrow_metadata(self, client):
        test_client, fake_state = client
        resp = test_client.post("/v1/tasks/submit", json=_submission("atask_pr"))
        assert resp.status_code == 200, resp.text
        entry = fake_state.payment_escrow.get_escrow_for_task("atask_pr")
        assert entry is not None
        assert "payload_ref" not in entry.metadata
        assert "payload_ref_signed" not in entry.metadata

    def test_signed_lock_payload_ref_also_stays_out_of_metadata(self, client):
        test_client, fake_state = client
        resp = test_client.post("/v1/tasks/submit", json=_submission("atask_pr_signed", signed=True))
        assert resp.status_code == 200, resp.text
        entry = fake_state.payment_escrow.get_escrow_for_task("atask_pr_signed")
        assert entry is not None
        assert entry.tx_hash_lock == LOCK_TX
        assert "payload_ref" not in entry.metadata
        assert "payload_ref_signed" not in entry.metadata

    def test_signed_lock_payload_ref_must_match_task_data(self, client):
        test_client, fake_state = client
        body = _submission("atask_pr_mismatch", signed=True)
        body["payment"]["lock_tx"]["payload"]["payload_ref"] = "QmOther"
        resp = test_client.post("/v1/tasks/submit", json=body)
        assert resp.status_code == 400, resp.text
        assert fake_state.payment_escrow.get_escrow_for_task("atask_pr_mismatch") is None

    def test_replay_does_not_backfill_payload_ref(self, client):
        test_client, fake_state = client
        entry = fake_state.payment_escrow.create_escrow(
            task_id="atask_pr2",
            chain_id=settings.default_chain_id,
            requester="0xBuyer",
            agent="0xAgent",
            amount=100,
            fee=0,
            timeout=3600.0,
        )
        entry.status = EscrowStatus.LOCKED
        entry.metadata["timeout_seconds"] = "3600.0"
        fake_state.payment_escrow.persist_entry(entry)
        resp = test_client.post("/v1/tasks/submit", json=_submission("atask_pr2", payload_ref="QmBackfill"))
        assert resp.status_code == 200, resp.text
        reloaded = fake_state.payment_escrow.get_escrow_for_task("atask_pr2")
        assert "payload_ref" not in reloaded.metadata
        assert "payload_ref_signed" not in reloaded.metadata


class TestPayloadEndpoint:
    def test_streams_payload_bytes_from_signed_lock_ref(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-p1")
        _install_fake_ipfs(monkeypatch, cat_content=b"hello-payload")
        resp = test_client.get("/v1/tasks/t-p1/payload")
        assert resp.status_code == 200, resp.text
        assert resp.content == b"hello-payload"
        assert resp.headers["content-type"].startswith("application/octet-stream")

    def test_unknown_task_404(self, client, monkeypatch):
        test_client, _ = client
        _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-nope/payload")
        assert resp.status_code == 404

    def test_lock_without_payload_ref_404(self, client, monkeypatch):
        test_client, fake_state = client
        fake_state.escrow_rpc.lock_payload = {}
        _mk_entry(fake_state, "t-p2")
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-p2/payload")
        assert resp.status_code == 404
        assert calls == []

    def test_malformed_lock_cid_never_reaches_kubo(self, client, monkeypatch):
        test_client, fake_state = client
        fake_state.escrow_rpc.lock_payload = {"payload_ref": "../../etc/passwd"}
        _mk_entry(fake_state, "t-p3")
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-p3/payload")
        assert resp.status_code == 404
        assert calls == []

    def test_legacy_metadata_ref_is_not_proxy_authority(self, client, monkeypatch):
        test_client, fake_state = client
        fake_state.escrow_rpc.lock_payload = {}
        _mk_entry(fake_state, "t-legacy", legacy_ref="QmVictim")
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-legacy/payload")
        assert resp.status_code == 404
        assert calls == []

    def test_bookkeeping_row_is_refused_even_with_legacy_ref(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-book", chain_locked=False, legacy_ref=PAYLOAD_REF)
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-book/payload")
        assert resp.status_code == 409
        assert calls == []

    def test_unsealed_lock_is_refused(self, client, monkeypatch):
        test_client, fake_state = client
        fake_state.escrow_rpc.sealed = False
        _mk_entry(fake_state, "t-unsealed")
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-unsealed/payload")
        assert resp.status_code == 409
        assert calls == []

    def test_preflight_size_over_cap_413(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-p4")
        monkeypatch.setenv("AGENT_TASK_PAYLOAD_PROXY_MAX_BYTES", "1024")
        _install_fake_ipfs(monkeypatch, cat_content=b"x" * 2048, dag_size=2048)
        resp = test_client.get("/v1/tasks/t-p4/payload")
        assert resp.status_code == 413

    def test_ipfs_cat_failure_is_502(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-p5")
        _install_fake_ipfs(monkeypatch, cat_status=500)
        resp = test_client.get("/v1/tasks/t-p5/payload")
        assert resp.status_code == 502

    def test_enforce_mode_requires_principal(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-p6")
        _install_fake_ipfs(monkeypatch)
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        resp = test_client.get("/v1/tasks/t-p6/payload")
        assert resp.status_code == 401


class TestExpectBinding:
    """#3138: ?expect= binds the served ref — the proxy may not substitute."""

    def test_expect_match_serves_bytes_and_ref_header(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-exp1")
        _install_fake_ipfs(monkeypatch, cat_content=b"payload-bytes")
        resp = test_client.get(f"/v1/tasks/t-exp1/payload?expect={PAYLOAD_REF}")
        assert resp.status_code == 200, resp.text
        assert resp.content == b"payload-bytes"
        assert resp.headers["x-aitbc-served-ref"] == PAYLOAD_REF

    def test_expect_mismatch_409_never_reaches_kubo(self, client, monkeypatch):
        """HEADLINE PIN: a caller naming a different CID gets refused."""
        test_client, fake_state = client
        _mk_entry(fake_state, "t-exp2")
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-exp2/payload?expect=QmNotThePayload")
        assert resp.status_code == 409
        assert calls == []

    def test_malformed_expect_400(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-exp3")
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-exp3/payload?expect=../../etc/passwd")
        assert resp.status_code == 400
        assert calls == []

    def test_no_expect_keeps_legacy_behavior(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-exp4")
        _install_fake_ipfs(monkeypatch, cat_content=b"legacy-ok")
        resp = test_client.get("/v1/tasks/t-exp4/payload")
        assert resp.status_code == 200
        assert resp.content == b"legacy-ok"


@pytest.mark.asyncio
async def test_keyed_concurrency_limiter_rejects_over_cap():
    limiter = tasks_router._KeyedConcurrencyLimiter(1)
    first = await limiter.acquire("same")
    assert first is not None
    assert await limiter.acquire("same") is None
    other = await limiter.acquire("other")
    assert other is not None
    await limiter.release(first)
    again = await limiter.acquire("same")
    assert again is not None
    await limiter.release(other)
    await limiter.release(again)
