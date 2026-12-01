"""#2967/#3389: GET /v1/tasks/{task_id}/result — party-scoped result proxy.

The proxy serves only a CID recorded from a provider-signed completion, and
only behind the escrow's sealed on-chain lock. Legacy unsigned metadata is
not proxy authority; streaming is async and byte-capped.
"""

from __future__ import annotations

import os
import time
import uuid
from datetime import UTC, datetime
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
RESULT_REF = "QmTestResult"


class FakeEscrowRPC:
    def __init__(self, *, sealed: bool = True):
        self.sealed = sealed

    async def transaction_status_async(self, tx_hash, chain_id=None):
        if not self.sealed:
            return {"status": "pending", "state": "pending"}
        return {"status": "confirmed", "block_height": 123, "payload": {}}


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


def _mk_entry(
    fake_state, task_id: str, *, signed_ref: str | None = None, legacy_ref: str | None = None, chain_locked: bool = True
):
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
    if signed_ref is not None:
        entry.metadata["result_ref_signed"] = signed_ref
    if legacy_ref is not None:
        entry.metadata["result_ref"] = legacy_ref
    if signed_ref is not None or legacy_ref is not None:
        fake_state.payment_escrow.persist_entry(entry)
    return entry


def _install_fake_ipfs(monkeypatch, cat_content: bytes = b"result-bytes", cat_status: int = 200, dag_size: int | None = None):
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


class TestResultProxy:
    def test_serves_signed_result_bytes(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-r1", signed_ref=RESULT_REF)
        _install_fake_ipfs(monkeypatch, cat_content=b"transcript-bytes")
        resp = test_client.get("/v1/tasks/t-r1/result")
        assert resp.status_code == 200, resp.text
        assert resp.content == b"transcript-bytes"

    def test_404_without_signed_result_ref(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-r2")
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-r2/result")
        assert resp.status_code == 404
        assert calls == []

    def test_legacy_unsigned_result_ref_is_ignored(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-legacy", legacy_ref=RESULT_REF)
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-legacy/result")
        assert resp.status_code == 404
        assert calls == []

    def test_404_malformed_signed_result_ref(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-r3", signed_ref="../../etc/passwd")
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-r3/result")
        assert resp.status_code == 404
        assert calls == []

    def test_404_unknown_task(self, client, monkeypatch):
        test_client, _ = client
        _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-unknown/result")
        assert resp.status_code == 404

    def test_413_oversized_dag_preflight(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-r4", signed_ref=RESULT_REF)
        _install_fake_ipfs(monkeypatch, dag_size=600 * 1024 * 1024)
        resp = test_client.get("/v1/tasks/t-r4/result")
        assert resp.status_code == 413

    def test_502_when_daemon_unreachable(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-r5", signed_ref=RESULT_REF)
        _install_fake_ipfs(monkeypatch, cat_status=500)
        resp = test_client.get("/v1/tasks/t-r5/result")
        assert resp.status_code == 502

    def test_unsealed_lock_is_refused(self, client, monkeypatch):
        test_client, fake_state = client
        fake_state.escrow_rpc.sealed = False
        _mk_entry(fake_state, "t-r6", signed_ref=RESULT_REF)
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-r6/result")
        assert resp.status_code == 409
        assert calls == []

    def test_bookkeeping_row_is_refused(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-book", signed_ref=RESULT_REF, chain_locked=False)
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-book/result")
        assert resp.status_code == 409
        assert calls == []

    def test_expect_match_serves_bytes_and_ref_header(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-exp1", signed_ref=RESULT_REF)
        _install_fake_ipfs(monkeypatch, cat_content=b"result-bytes")
        resp = test_client.get(f"/v1/tasks/t-exp1/result?expect={RESULT_REF}")
        assert resp.status_code == 200, resp.text
        assert resp.content == b"result-bytes"
        assert resp.headers["x-aitbc-served-ref"] == RESULT_REF

    def test_expect_mismatch_409_never_reaches_kubo(self, client, monkeypatch):
        """HEADLINE PIN: the proxy refuses to serve a different ref than asked."""
        test_client, fake_state = client
        _mk_entry(fake_state, "t-exp2", signed_ref=RESULT_REF)
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-exp2/result?expect=QmSubstituted")
        assert resp.status_code == 409
        assert calls == []

    def test_malformed_expect_400(self, client, monkeypatch):
        test_client, fake_state = client
        _mk_entry(fake_state, "t-exp3", signed_ref=RESULT_REF)
        calls = _install_fake_ipfs(monkeypatch)
        resp = test_client.get("/v1/tasks/t-exp3/result?expect=bad!!ref")
        assert resp.status_code == 400
        assert calls == []


class TestCompleteRecordsResultRef:
    """The write path records only a provider-signed result_ref."""

    def _locked(self, escrow, task_id: str, agent: str, amount: int = 100):
        entry = escrow.create_escrow(task_id=task_id, chain_id="c", requester="0xBuyer", agent=agent, amount=amount)
        escrow.lock(entry.escrow_id)
        return entry

    def _complete(self, test_client, task_id: str, pk: str, *, sign_result_ref: bool = True, **body_extra):
        from aitbc.crypto.crypto import sign_transaction_data

        signed_at = int(time.time())
        fields: dict = {"action": "complete", "task_id": task_id, "signed_at": signed_at, "amount_units": 30}
        if sign_result_ref and isinstance(body_extra.get("result_ref"), str):
            fields["result_ref"] = body_extra["result_ref"]
        sig = sign_transaction_data(fields, pk)
        return test_client.post(
            f"/v1/tasks/{task_id}/complete",
            json={"signed_at": signed_at, "signature": sig, "amount_units": 30, **body_extra},
        )

    def test_complete_records_signed_result_ref(self, client):
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        self._locked(fake_state.payment_escrow, "t-rec", derive_ethereum_address(pk))
        resp = self._complete(test_client, "t-rec", pk, result_ref="QmResultCid123")
        assert resp.status_code == 200, resp.text
        entry = fake_state.payment_escrow.get_escrow_for_task("t-rec")
        assert entry.metadata.get("result_ref_signed") == "QmResultCid123"
        assert "result_ref" not in entry.metadata

    def test_req_v1_signature_covers_result_ref(self, client):
        from aitbc.crypto.agent_envelope import sign_request_claim
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        self._locked(fake_state.payment_escrow, "t-req", derive_ethereum_address(pk))
        timestamp = datetime.now(UTC).isoformat()
        nonce = uuid.uuid4().hex
        claim = {
            "task_id": "t-req",
            "timestamp": timestamp,
            "nonce": nonce,
            "amount_units": 30,
            "result_ref": "QmReqResult",
        }
        resp = test_client.post(
            "/v1/tasks/t-req/complete",
            json={
                "amount_units": 30,
                "timestamp": timestamp,
                "nonce": nonce,
                "agent_signature": sign_request_claim(claim, pk),
                "result_ref": "QmReqResult",
            },
        )
        assert resp.status_code == 200, resp.text
        assert fake_state.payment_escrow.get_escrow_for_task("t-req").metadata.get("result_ref_signed") == "QmReqResult"

    def test_complete_accepts_but_ignores_legacy_unsigned_result_ref(self, client):
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        self._locked(fake_state.payment_escrow, "t-old", derive_ethereum_address(pk))
        resp = self._complete(test_client, "t-old", pk, sign_result_ref=False, result_ref="QmUnsignedResult")
        assert resp.status_code == 200, resp.text
        entry = fake_state.payment_escrow.get_escrow_for_task("t-old")
        assert "result_ref_signed" not in entry.metadata
        assert entry.status == EscrowStatus.RELEASED

    def test_complete_rejects_tampered_signed_result_ref(self, client):
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key, sign_transaction_data

        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        self._locked(fake_state.payment_escrow, "t-tamper", derive_ethereum_address(pk))
        signed_at = int(time.time())
        fields = {
            "action": "complete",
            "task_id": "t-tamper",
            "signed_at": signed_at,
            "amount_units": 30,
            "result_ref": "QmOriginal",
        }
        sig = sign_transaction_data(fields, pk)
        resp = test_client.post(
            "/v1/tasks/t-tamper/complete",
            json={"signed_at": signed_at, "signature": sig, "amount_units": 30, "result_ref": "QmTampered"},
        )
        assert resp.status_code == 403
        entry = fake_state.payment_escrow.get_escrow_for_task("t-tamper")
        assert entry.status == EscrowStatus.LOCKED
        assert "result_ref_signed" not in entry.metadata

    def test_complete_ignores_malformed_result_ref(self, client):
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        self._locked(fake_state.payment_escrow, "t-mal", derive_ethereum_address(pk))
        resp = self._complete(test_client, "t-mal", pk, result_ref="/ipfs/../../evil")
        assert resp.status_code == 200, resp.text
        entry = fake_state.payment_escrow.get_escrow_for_task("t-mal")
        assert "result_ref_signed" not in entry.metadata
        assert entry.status == EscrowStatus.RELEASED

    def test_complete_without_result_ref_still_releases(self, client):
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        self._locked(fake_state.payment_escrow, "t-plain", derive_ethereum_address(pk))
        resp = self._complete(test_client, "t-plain", pk)
        assert resp.status_code == 200, resp.text
        entry = fake_state.payment_escrow.get_escrow_for_task("t-plain")
        assert "result_ref_signed" not in entry.metadata
        assert entry.status == EscrowStatus.RELEASED

    def test_result_roundtrip_after_signed_complete(self, client, monkeypatch):
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

        test_client, fake_state = client
        pk = generate_ethereum_private_key()
        entry = self._locked(fake_state.payment_escrow, "t-wired", derive_ethereum_address(pk))
        resp = self._complete(test_client, "t-wired", pk, result_ref="QmWiredResult")
        assert resp.status_code == 200, resp.text
        entry.tx_hash_lock = LOCK_TX
        fake_state.payment_escrow.persist_entry(entry)
        _install_fake_ipfs(monkeypatch, cat_content=b"wired-result-bytes")
        resp = test_client.get("/v1/tasks/t-wired/result")
        assert resp.status_code == 200, resp.text
        assert resp.content == b"wired-result-bytes"
