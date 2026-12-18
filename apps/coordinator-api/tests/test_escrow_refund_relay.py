"""Tests for POST /v1/escrow/refund (ESCROW-REFUND-1).

The relay forwards ``{job_id, reason?}`` to the settlement node's
``/rpc/escrow/{job_id}/refund`` — a route the node signs itself; the chain
additionally requires the settlement credential as ``X-Settlement-Key``
(#1917) on top of ``X-API-Key``, which the relay forwards — so these
tests pin the JWT-side ruling from
#471: the on-chain escrow's ``buyer`` must equal the wallet bound to the
JWT subject (admin exempt), the coordinator ``job`` row must exist and be
terminal-unpaid (FAILED/CANCELED/EXPIRED, or past ``expires_at``),
COMPLETED is never refundable, a sealed on-chain ``software_job``
completion record fails closed, replays return the stored tx_hash without
a second chain call, and chain failures map 4xx → same code / else →
502. The chain client is stubbed — no live calls.

Each test uses a unique JWT ``sub``: the per-client rate limiter keys on
the credential, and a shared sub could share a bucket across tests.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx
from sqlmodel import Session, select

from aitbc.auth import create_access_token
from aitbc.exceptions import NetworkError
from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.infrastructure.domain.user import User, Wallet
from coordinator_api.contexts.payments.domain.escrow_refund_relay import EscrowRefundRelay
from coordinator_api.contexts.payments.services.escrow_refund_relay import EscrowRefundRelayService

BUYER = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"
OTHER_BUYER = "0x11cD222222eF3496344cFA78fe025c3B48Caf435"
PROVIDER = "0xF4924759508E420eeD947BD33326731B11c4B7Df"

PATCH_TARGET = "coordinator_api.contexts.payments.services.escrow_refund_relay.AsyncAITBCHTTPClient"

PAST = datetime.now(UTC) - timedelta(hours=1)
FUTURE = datetime.now(UTC) + timedelta(hours=1)


def _payload(job_id: str = "job_1", reason: str | None = None) -> dict:
    body: dict = {"job_id": job_id}
    if reason is not None:
        body["reason"] = reason
    return body


def _escrow_state(
    buyer: str = BUYER,
    state: str = "funded",
    **extra,
) -> dict:
    escrow = {
        "job_id": "job_1",
        "contract_id": "0xc1",
        "state": state,
        "buyer": buyer,
        "provider": PROVIDER,
        "amount": "2.0",
        "released_at": None,
        "refunded_at": None,
        "release_tx_hash": None,
        "refund_tx_hash": None,
    }
    escrow.update(extra)
    return escrow


def _actor(db_session: Session, sub: str, buyer: str = BUYER) -> dict[str, str]:
    """Bind *buyer* to *sub* and return its JWT headers.

    ``wallets.address`` is unique — when several actors share a buyer in one
    test DB the wallet row is re-pointed at the latest sub.
    """
    if db_session.get(User, sub) is None:
        db_session.add(User(id=sub, email=f"{sub}@example.com", username=sub))
    existing = db_session.execute(select(Wallet).where(Wallet.address == buyer.lower())).scalars().first()
    if existing is not None:
        existing.user_id = sub
    else:
        db_session.add(Wallet(user_id=sub, address=buyer.lower()))
    db_session.commit()
    return {"Authorization": f"Bearer {create_access_token(sub, 'client')}"}


def _token(sub: str, role: str = "client") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(sub, role)}"}


def _add_job(
    db_session: Session,
    job_id: str = "job_1",
    client_id: str = "client-1",
    state: str = "FAILED",
    expires_at: datetime = FUTURE,
) -> Job:
    job = Job(
        id=job_id,
        client_id=client_id,
        state=state,
        payload={},
        constraints={},
        expires_at=expires_at,
    )
    db_session.add(job)
    db_session.commit()
    return job


def _add_payment(db_session: Session, job_id: str = "job_1", status: str = "escrowed", **extra) -> JobPayment:
    payment = JobPayment(job_id=job_id, amount=Decimal("2.0"), status=status, **extra)
    db_session.add(payment)
    db_session.commit()
    return payment


def _chain_client_mock(
    escrow: dict | None = None,
    refund: dict | None = None,
    transactions: list | None = None,
    side_effect: Exception | None = None,
    get_side_effect: Exception | None = None,
    get_json_side_effect: Exception | None = None,
):
    client = AsyncMock()
    # #3008: the node marks the escrow refunded at refund-submit time, so
    # the default fixture flips to a refunded escrow after a settled refund
    # POST — an explicit ``escrow`` stays a fixed fixture.
    settled = {"done": False, "hash": None}

    async def _get(url, *args, **kwargs):
        if get_side_effect is not None:
            raise get_side_effect
        if isinstance(escrow, dict):
            return escrow
        payload = _escrow_state()
        if settled["done"]:
            payload.update(
                {
                    "state": "refunded",
                    "refunded_at": "2026-10-27T00:00:00+00:00",
                    "refund_tx_hash": settled["hash"],
                }
            )
        return payload

    client.get.side_effect = _get
    if get_json_side_effect is not None:
        client.get_json.side_effect = get_json_side_effect
    else:
        client.get_json.return_value = transactions if transactions is not None else []
    refund_payload = refund or {"success": True, "refund_tx_hash": "0xref1", "contract_id": "0xc1"}

    async def _post(url, *args, **kwargs):
        if side_effect is not None:
            raise side_effect
        if isinstance(refund_payload, dict) and refund_payload.get("success") is True and refund_payload.get("refund_tx_hash"):
            settled["done"] = True
            settled["hash"] = refund_payload["refund_tx_hash"]
        return refund_payload

    client.post = AsyncMock(side_effect=_post)
    return client


def _network_error(status_code: int, detail: str | None = None, method: str = "POST") -> NetworkError:
    request = httpx.Request(method, "http://node.invalid/rpc/escrow/x")
    response = httpx.Response(status_code, json={"detail": detail} if detail else {}, request=request)
    http_error = httpx.HTTPStatusError(f"status {status_code}", request=request, response=response)
    error = NetworkError(f"{method} request failed")
    error.__cause__ = http_error
    return error


def _completed_job_tx(job_id: str = "job_1") -> dict:
    return {
        "transaction_id": 7,
        "tx_hash": "0xjobdone",
        "block_height": 42,
        "sender": BUYER,
        "payload": {"action": "software_job", "job_id": job_id, "status": "completed"},
        "type": "GPU_MARKET",
    }


class TestEscrowRefundRelay:
    def test_refund_happy_path_failed_job(self, client, db_session):
        headers = _actor(db_session, "c-happy")
        _add_job(db_session, client_id="c-happy", state="FAILED")
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["refund_tx_hash"] == "0xref1"
        # Escrow read for the buyer binding, job-record conflict check, then refund posted.
        assert "/rpc/escrow/job_1" in mock_client.get.call_args.args[0]
        assert "/rpc/transactions" in mock_client.get_json.call_args.args[0]
        assert mock_client.get_json.call_args.kwargs["params"]["job_id"] == "job_1"
        assert "/rpc/escrow/job_1/refund" in mock_client.post.call_args.args[0]
        sent = mock_client.post.call_args.kwargs["json"]
        # No caller-chosen amount — only the reason is forwarded.
        assert sent == {"reason": "buyer_requested"}
        assert "amount" not in sent

    def test_refund_forwards_settlement_key(self, client, db_session, monkeypatch):
        """#1917: the chain refund route requires X-Settlement-Key in
        addition to X-API-Key; the relay must forward the configured
        BLOCKCHAIN_RPC_SETTLEMENT_API_KEY."""
        from coordinator_api.config import settings

        monkeypatch.setattr(settings, "blockchain_rpc_settlement_api_key", "settle-test-key")
        headers = _actor(db_session, "c-settle")
        _add_job(db_session, client_id="c-settle", state="FAILED")
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        assert mock_client.post.call_args.kwargs["headers"] == {"X-Settlement-Key": "settle-test-key"}

    def test_refund_no_settlement_key_sends_no_header(self, client, db_session, monkeypatch):
        """Unconfigured settlement key → empty headers; the chain then
        refuses (fail-closed), which is the intended behaviour."""
        from coordinator_api.config import settings

        monkeypatch.setattr(settings, "blockchain_rpc_settlement_api_key", "")
        headers = _actor(db_session, "c-nosettle")
        _add_job(db_session, client_id="c-nosettle", state="FAILED")
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        assert mock_client.post.call_args.kwargs["headers"] == {}

    def test_refund_forwards_reason(self, client, db_session):
        headers = _actor(db_session, "c-reason")
        _add_job(db_session, client_id="c-reason", state="FAILED")
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(reason="job_failed"), headers=headers)
        assert resp.status_code == 200
        assert mock_client.post.call_args.kwargs["json"] == {"reason": "job_failed"}

    def test_refund_reason_allowlist(self, client, db_session):
        headers = _actor(db_session, "c-badreason")
        _add_job(db_session, client_id="c-badreason", state="FAILED")
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(reason="spite"), headers=headers)
        assert resp.status_code in (400, 422)
        mock_client.post.assert_not_called()

    def test_refund_terminal_states_pass(self, client, db_session):
        for i, state in enumerate(("CANCELED", "EXPIRED", "FAILED")):
            sub = f"c-term{i}"
            headers = _actor(db_session, sub)
            job_id = f"job_term_{i}"
            _add_job(db_session, job_id=job_id, client_id=sub, state=state)
            mock_client = _chain_client_mock(refund={"refund_tx_hash": f"0x{i}"})
            with patch(PATCH_TARGET, return_value=mock_client):
                resp = client.post("/v1/escrow/refund", json=_payload(job_id), headers=headers)
            assert resp.status_code == 200, f"{state}: {resp.text}"

    def test_refund_running_past_expiry_passes(self, client, db_session):
        """A QUEUED/RUNNING job becomes refundable once its own expires_at
        has passed — the same bound the sweeper refunds on."""
        headers = _actor(db_session, "c-oldrun")
        _add_job(db_session, job_id="job_old", client_id="c-oldrun", state="RUNNING", expires_at=PAST)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload("job_old"), headers=headers)
        assert resp.status_code == 200, resp.text

    def test_refund_running_before_expiry_conflict(self, client, db_session):
        headers = _actor(db_session, "c-running")
        _add_job(db_session, client_id="c-running", state="RUNNING", expires_at=FUTURE)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 409
        mock_client.post.assert_not_called()

    def test_refund_completed_job_never_refundable(self, client, db_session):
        """COMPLETED → 409 even with an unreleased lock — release is the
        path for it. Mutation check: deleting this rule must fail here."""
        headers = _actor(db_session, "c-completed")
        _add_job(db_session, client_id="c-completed", state="COMPLETED")
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 409
        assert "COMPLETED" in resp.json()["detail"]
        mock_client.post.assert_not_called()

    def test_refund_completed_past_expiry_still_409(self, client, db_session):
        """Director ruling: expiry does NOT make a COMPLETED job refundable."""
        headers = _actor(db_session, "c-completed-old")
        _add_job(db_session, client_id="c-completed-old", state="COMPLETED", expires_at=PAST)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 409
        mock_client.post.assert_not_called()

    def test_refund_market_escrow_without_expiry_refused(self, client, db_session):
        """#3979: a market-minted escrow whose row carries no expires_at
        cannot prove the anti-clawback window — fail closed onto the
        settlement-node path. Mutation check: skipping the expiry
        requirement must fail here."""
        headers = _actor(db_session, "c-minted")
        mock_client = _chain_client_mock(escrow=_escrow_state(job_id="mkt_job_9"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload("mkt_job_9"), headers=headers)
        assert resp.status_code == 409
        assert "expiry" in resp.json()["detail"]
        mock_client.post.assert_not_called()

    def test_refund_market_escrow_expired_passes(self, client, db_session):
        """#3979: the custody-safe case — buyer-bound, still locked, expiry
        window passed → the relay forwards the refund with no coordinator
        job row at all."""
        headers = _actor(db_session, "c-mktexp")
        escrow = _escrow_state(job_id="mkt_job_exp", expires_at=PAST.isoformat())
        mock_client = _chain_client_mock(escrow=escrow)
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload("mkt_job_exp"), headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["refund_tx_hash"] == "0xref1"
        assert "/rpc/escrow/mkt_job_exp/refund" in mock_client.post.call_args.args[0]

    def test_refund_market_escrow_within_window_conflict(self, client, db_session):
        """#3979: a live hire is never clawed back mid-job — expiry in the
        future refuses before any chain POST."""
        headers = _actor(db_session, "c-mktlive")
        escrow = _escrow_state(job_id="mkt_job_live", expires_at=FUTURE.isoformat())
        mock_client = _chain_client_mock(escrow=escrow)
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload("mkt_job_live"), headers=headers)
        assert resp.status_code == 409
        assert "hire window" in resp.json()["detail"]
        mock_client.post.assert_not_called()

    def test_refund_market_escrow_buyer_mismatch_forbidden(self, client, db_session):
        """#3979: the buyer binding still owns the market path — a caller
        whose wallet is not the escrow buyer is refused before the gate."""
        headers = _actor(db_session, "c-mktnotbuyer", buyer="0xotherbuyer")
        escrow = _escrow_state(job_id="mkt_job_x", expires_at=PAST.isoformat())
        mock_client = _chain_client_mock(escrow=escrow)
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload("mkt_job_x"), headers=headers)
        assert resp.status_code == 403
        mock_client.post.assert_not_called()

    def test_refund_market_escrow_sealed_completion_conflict(self, client, db_session):
        """#3979: a sealed software_job=completed record refuses the market
        refund too — provider earned the release."""
        headers = _actor(db_session, "c-mktdone")
        escrow = _escrow_state(job_id="mkt_job_done", expires_at=PAST.isoformat())
        mock_client = _chain_client_mock(escrow=escrow, transactions=[_completed_job_tx("mkt_job_done")])
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload("mkt_job_done"), headers=headers)
        assert resp.status_code == 409
        assert "completed" in resp.json()["detail"]
        mock_client.post.assert_not_called()

    def test_refund_market_escrow_malformed_expiry_refused(self, client, db_session):
        """#3979: an unparseable expires_at fails closed exactly like a
        missing one — the window must be proven, not guessed."""
        headers = _actor(db_session, "c-mktbadexp")
        escrow = _escrow_state(job_id="mkt_job_bad", expires_at="not-a-date")
        mock_client = _chain_client_mock(escrow=escrow)
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload("mkt_job_bad"), headers=headers)
        assert resp.status_code == 409
        mock_client.post.assert_not_called()

    def test_refund_job_owned_by_other_client_forbidden(self, client, db_session):
        headers = _actor(db_session, "c-notowner")
        db_session.add(User(id="other-owner", email="o@example.com", username="other-owner"))
        _add_job(db_session, client_id="other-owner", state="FAILED")
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 403
        mock_client.post.assert_not_called()

    def test_refund_buyer_mismatch_forbidden(self, client, db_session):
        """Mutation check: dropping the buyer binding must fail here."""
        headers = _actor(db_session, "c-wrongbuyer", buyer=OTHER_BUYER)
        _add_job(db_session, client_id="c-wrongbuyer", state="FAILED")
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 403
        mock_client.post.assert_not_called()

    def test_refund_admin_any_buyer_and_owner(self, client, db_session):
        db_session.add(User(id="someone-else", email="s@example.com", username="someone-else"))
        _add_job(db_session, client_id="someone-else", state="FAILED")
        mock_client = _chain_client_mock(refund={"success": True, "refund_tx_hash": "0xadm", "contract_id": "0xc1"})
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=_token("operator", role="admin"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["refund_tx_hash"] == "0xadm"

    def test_refund_replay_returns_stored_tx(self, client, db_session):
        headers = _actor(db_session, "c-replay")
        _add_job(db_session, client_id="c-replay", state="FAILED")
        mock_client = _chain_client_mock(refund={"success": True, "refund_tx_hash": "0xref9", "contract_id": "0xc1"})
        with patch(PATCH_TARGET, return_value=mock_client):
            first = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
            second = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert first.status_code == second.status_code == 200
        assert second.json()["refund_tx_hash"] == "0xref9"
        assert second.json()["duplicate"] is True
        assert mock_client.post.call_count == 1

    def test_refund_already_refunded_on_chain(self, client, db_session):
        """An escrow the chain already refunded returns its tx without a
        refund POST — cross-caller dedup after a lost reply."""
        headers = _actor(db_session, "c-orefunded")
        _add_job(db_session, client_id="c-orefunded", state="FAILED")
        mock_client = _chain_client_mock(
            escrow=_escrow_state(state="refunded", refunded_at="2026-10-27T00:00:00", refund_tx_hash="0xoldref")
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200
        assert resp.json()["refund_tx_hash"] == "0xoldref"
        assert resp.json()["duplicate"] is True
        mock_client.post.assert_not_called()
        row = db_session.execute(select(EscrowRefundRelay).where(EscrowRefundRelay.job_id == "job_1")).scalars().first()
        assert row is not None and row.tx_hash == "0xoldref"

    def test_refund_released_escrow_conflict(self, client, db_session):
        headers = _actor(db_session, "c-released")
        _add_job(db_session, client_id="c-released", state="FAILED")
        mock_client = _chain_client_mock(escrow=_escrow_state(state="released", released_at="2026-10-27T00:00:00"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 409
        mock_client.post.assert_not_called()

    def test_refund_job_payment_released_conflict(self, client, db_session):
        """Secondary evidence: a released job_payments row refuses before the
        chain call even when the escrow row still reads funded."""
        headers = _actor(db_session, "c-prel")
        _add_job(db_session, client_id="c-prel", state="FAILED")
        _add_payment(db_session, status="released", released_at=datetime.now(UTC))
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 409
        mock_client.post.assert_not_called()

    def test_refund_stale_local_marker_redrives_instead_of_answering_success(self, client, db_session):
        """#3032: a job_payments ``refunded`` marker is submission-time
        evidence, not settlement. With the escrow still funded on-chain the
        marker is stale — the relay must re-drive the refund, not replay
        ``0xpayref`` as success while the funds stay locked."""
        headers = _actor(db_session, "c-pref")
        _add_job(db_session, client_id="c-pref", state="FAILED")
        _add_payment(db_session, status="refunded", refunded_at=datetime.now(UTC), refund_transaction_hash="0xpayref")
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["refund_tx_hash"] == "0xref1"
        assert resp.json()["duplicate"] is False
        mock_client.post.assert_called_once()

    def test_dedup_row_adopts_authoritative_hash_when_chain_names_a_different_attempt(self, client, db_session):
        """#3032: escrow reads refunded under ``0xauthoritative`` while the
        relay row cached ``0xstale`` — the chain's hash replaces the cache
        and is returned; no second submission."""
        headers = _actor(db_session, "c-diverge")
        _add_job(db_session, client_id="c-diverge", state="FAILED")
        db_session.add(EscrowRefundRelay(client_id="c-diverge", job_id="job_1", tx_hash="0xstale", contract_id="0xc1"))
        db_session.commit()
        mock_client = _chain_client_mock(
            escrow=_escrow_state(state="refunded", refunded_at="2026-10-27T00:00:00", refund_tx_hash="0xauthoritative")
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["refund_tx_hash"] == "0xauthoritative"
        assert resp.json()["duplicate"] is True
        mock_client.post.assert_not_called()
        row = db_session.execute(select(EscrowRefundRelay).where(EscrowRefundRelay.job_id == "job_1")).scalars().first()
        assert row is not None and row.tx_hash == "0xauthoritative"

    def test_dedup_replay_preserved_when_cached_hash_matches_chain(self, client, db_session):
        """#3032 control: cached hash == chain hash → plain replay, no heal."""
        headers = _actor(db_session, "c-match")
        _add_job(db_session, client_id="c-match", state="FAILED")
        db_session.add(EscrowRefundRelay(client_id="c-match", job_id="job_1", tx_hash="0xsame", contract_id="0xc1"))
        db_session.commit()
        mock_client = _chain_client_mock(
            escrow=_escrow_state(state="refunded", refunded_at="2026-10-27T00:00:00", refund_tx_hash="0xsame")
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["refund_tx_hash"] == "0xsame"
        assert resp.json()["duplicate"] is True
        mock_client.post.assert_not_called()
        row = db_session.execute(select(EscrowRefundRelay).where(EscrowRefundRelay.job_id == "job_1")).scalars().first()
        assert row is not None and row.tx_hash == "0xsame"

    def test_dedup_replay_when_chain_omits_refund_hash(self, client, db_session):
        """#3032: a refunded escrow that names no ``refund_tx_hash`` gives
        no authoritative alternative — the cached hash still replays."""
        headers = _actor(db_session, "c-nohash")
        _add_job(db_session, client_id="c-nohash", state="FAILED")
        db_session.add(EscrowRefundRelay(client_id="c-nohash", job_id="job_1", tx_hash="0xcached", contract_id="0xc1"))
        db_session.commit()
        mock_client = _chain_client_mock(escrow=_escrow_state(state="refunded", refunded_at="2026-10-27T00:00:00"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["refund_tx_hash"] == "0xcached"
        assert resp.json()["duplicate"] is True
        mock_client.post.assert_not_called()

    def test_refund_software_job_completed_fails_closed(self, client, db_session):
        """A sealed on-chain software_job=completed record contradicting a
        terminal-unpaid coordinator row → 409. Mutation check: skipping
        the conflict check must fail here."""
        headers = _actor(db_session, "c-conflict")
        _add_job(db_session, client_id="c-conflict", state="FAILED")
        mock_client = _chain_client_mock(transactions=[_completed_job_tx()])
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 409
        mock_client.post.assert_not_called()

    def test_refund_job_record_lookup_failure_fails_closed(self, client, db_session):
        """A failed on-chain record lookup refuses — the check cannot be
        skipped by knocking out the query."""
        headers = _actor(db_session, "c-lookupfail")
        _add_job(db_session, client_id="c-lookupfail", state="FAILED")
        mock_client = _chain_client_mock(get_json_side_effect=NetworkError("GET request failed: timeout"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 502
        mock_client.post.assert_not_called()

    def test_refund_unsealed_completed_record_ignored(self, client, db_session):
        """A mempool (unsealed) software_job record is not evidence."""
        headers = _actor(db_session, "c-unsealed")
        _add_job(db_session, client_id="c-unsealed", state="FAILED")
        tx = _completed_job_tx()
        tx["block_height"] = None
        mock_client = _chain_client_mock(transactions=[tx])
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text

    def test_refund_chain_4xx_passthrough(self, client, db_session):
        headers = _actor(db_session, "c-4xx")
        _add_job(db_session, client_id="c-4xx", state="FAILED")
        mock_client = _chain_client_mock(side_effect=_network_error(400, "Escrow already in final state: refunded"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Escrow already in final state: refunded"

    def test_refund_chain_425_unsealed_passthrough(self, client, db_session):
        """The chain's 425 'lock not yet sealed' is a retryable refusal —
        its own message passes through at the same status."""
        headers = _actor(db_session, "c-425")
        _add_job(db_session, client_id="c-425", state="FAILED")
        mock_client = _chain_client_mock(
            side_effect=_network_error(425, "lock tx 0xl for job_id=job_1 is neither sealed nor present in the hub mempool")
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 425
        assert "neither sealed" in resp.json()["detail"]

    def test_refund_chain_5xx_is_502(self, client, db_session):
        headers = _actor(db_session, "c-5xx")
        _add_job(db_session, client_id="c-5xx", state="FAILED")
        mock_client = _chain_client_mock(side_effect=_network_error(503, "EscrowManager not initialised"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 502

    def test_refund_chain_timeout_is_502(self, client, db_session):
        headers = _actor(db_session, "c-timeout")
        _add_job(db_session, client_id="c-timeout", state="FAILED")
        mock_client = _chain_client_mock(side_effect=NetworkError("POST request failed: timeout"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 502

    def test_refund_escrow_lookup_5xx_is_502(self, client, db_session):
        """A failed escrow read must fail closed — the buyer binding cannot
        be checked, so the refund must not be attempted."""
        headers = _actor(db_session, "c-getdown")
        _add_job(db_session, client_id="c-getdown", state="FAILED")
        mock_client = _chain_client_mock(get_side_effect=NetworkError("GET request failed: timeout"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 502
        mock_client.post.assert_not_called()

    def test_refund_escrow_not_found_passthrough(self, client, db_session):
        headers = _actor(db_session, "c-404")
        _add_job(db_session, job_id="nope", client_id="c-404", state="FAILED")
        mock_client = _chain_client_mock(get_side_effect=_network_error(404, "No escrow found for job_id=nope", method="GET"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload("nope"), headers=headers)
        assert resp.status_code == 404
        mock_client.post.assert_not_called()

    def test_refund_row_persisted(self, client, db_session):
        headers = _actor(db_session, "c-row")
        _add_job(db_session, job_id="job_row", client_id="c-row", state="FAILED")
        mock_client = _chain_client_mock(refund={"success": True, "refund_tx_hash": "0xrow", "contract_id": "0xc9"})
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload("job_row"), headers=headers)
        assert resp.status_code == 200
        row = db_session.execute(select(EscrowRefundRelay).where(EscrowRefundRelay.job_id == "job_row")).scalars().first()
        assert row is not None
        assert row.client_id == "c-row"
        assert row.tx_hash == "0xrow"
        assert row.contract_id == "0xc9"

    def test_dedup_result_requires_ownership(self, client, db_session):
        """A caller who knows the job_id but isn't the buyer must 403 —
        even when a relay row already exists (ownership runs before dedup).
        """
        db_session.add(
            EscrowRefundRelay(
                client_id="other-client",
                job_id="job_1",
                tx_hash="0xstored",
                contract_id="0xc1",
            )
        )
        db_session.commit()
        headers = _actor(db_session, "c-notbuyer", buyer=OTHER_BUYER)
        _add_job(db_session, client_id="c-notbuyer", state="FAILED")
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 403

    def test_concurrent_duplicate_insert_returns_stored_not_500(self, client, db_session):
        """Loser of a same-job_id insert race gets the stored result, not a 500."""
        headers = _actor(db_session, "c-racy")
        _add_job(db_session, client_id="c-racy", state="FAILED")

        def racy_commit():
            engine = db_session.get_bind()
            with engine.begin() as conn:
                conn.execute(
                    EscrowRefundRelay.__table__.insert().values(
                        client_id="other-client", job_id="job_1", tx_hash="0xwinner", contract_id="0xc1"
                    )
                )
            from sqlalchemy.exc import IntegrityError

            raise IntegrityError("INSERT", {}, Exception("unique job_id"))

        mock_client = _chain_client_mock()
        with patch.object(db_session, "commit", side_effect=racy_commit), patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["refund_tx_hash"] == "0xwinner"
        assert resp.json()["duplicate"] is True

    def test_refund_dead_stored_hash_redrives_replacement(self, client, db_session):
        """#3008: stored tx_hash + escrow state proving the attempt dead
        (apply-rejected, node record corrected back to funded) → the relay
        must re-drive a replacement refund, never replay the corpse."""
        headers = _actor(db_session, "c-deadhash")
        _add_job(db_session, client_id="c-deadhash", state="FAILED")
        db_session.add(EscrowRefundRelay(client_id="c-deadhash", job_id="job_1", tx_hash="0xdead", contract_id="0xc1"))
        db_session.commit()
        mock_client = _chain_client_mock(refund={"success": True, "refund_tx_hash": "0xnew", "contract_id": "0xc1"})
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["refund_tx_hash"] == "0xnew"
        assert resp.json()["duplicate"] is False
        # The replacement was actually submitted to the chain.
        assert "/rpc/escrow/job_1/refund" in mock_client.post.call_args.args[0]
        # And the dedup row now carries the live hash, not the dead one.
        row = db_session.execute(select(EscrowRefundRelay).where(EscrowRefundRelay.job_id == "job_1")).scalars().first()
        assert row is not None and row.tx_hash == "0xnew"

    def test_refund_stored_hash_replays_while_escrow_refunded(self, client, db_session):
        """#3008 other direction: stored tx_hash + escrow still refunded
        (pending or confirmed — the node marks refunded_at at submission)
        → replay the stored result, no second chain call, no double-refund."""
        headers = _actor(db_session, "c-livehash")
        _add_job(db_session, client_id="c-livehash", state="FAILED")
        db_session.add(EscrowRefundRelay(client_id="c-livehash", job_id="job_1", tx_hash="0xlive", contract_id="0xc1"))
        db_session.commit()
        mock_client = _chain_client_mock(
            escrow=_escrow_state(state="refunded", refunded_at="2026-10-27T00:00:00", refund_tx_hash="0xlive")
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["refund_tx_hash"] == "0xlive"
        assert resp.json()["duplicate"] is True
        mock_client.post.assert_not_called()
        row = db_session.execute(select(EscrowRefundRelay).where(EscrowRefundRelay.job_id == "job_1")).scalars().first()
        assert row is not None and row.tx_hash == "0xlive"

    def test_refund_per_client_hourly_cap(self, client, db_session, monkeypatch):
        """Director ruling: a per-client hourly cap stops a stolen JWT from
        sweeping locks. Eleven requests on one credential → the last is 429."""
        # apps/blockchain-node/tests/conftest.py sets AITBC_ENABLE_RATE_LIMITING=false
        # process-wide at import; this test exists to prove the cap fires, so it
        # re-enables the limiter for its own run (#1219).
        monkeypatch.setenv("AITBC_ENABLE_RATE_LIMITING", "true")
        mock_client = _chain_client_mock(get_side_effect=NetworkError("GET failed"))
        headers = _token("cap-user")
        with patch(PATCH_TARGET, return_value=mock_client):
            codes = [
                client.post("/v1/escrow/refund", json=_payload(f"job_cap_{i}"), headers=headers).status_code for i in range(11)
            ]
        assert 429 in codes
        assert codes[-1] == 429


def _fast_refund_settle_poll(monkeypatch) -> None:
    """Shrink the #4861 settle-wait so pins don't sleep for real."""
    monkeypatch.setattr("coordinator_api.contexts.payments.services.escrow_refund_relay._REFUND_SETTLE_WAIT_SECONDS", 0.3)
    monkeypatch.setattr("coordinator_api.contexts.payments.services.escrow_refund_relay._REFUND_SETTLE_POLL_SECONDS", 0.01)


def _inflight_refund_client(*, seal_after_post_gets: int | None):
    """Chain mock for #4861: the refund POST answers the chain's inflight
    payload; the escrow GET then serves the contract-cache lie —
    ``state: "refunded"`` with unmarked row fields — until
    ``seal_after_post_gets`` reads after the POST have passed, when the
    row promotes with the sealed leg's hash. ``None`` = never seals."""
    client = AsyncMock()
    state = {"gets": 0, "posted": False}

    inflight = {
        "success": False,
        "inflight": True,
        "contract_id": "0xc1",
        "job_id": "job_1",
        "message": "escrow refund leg submitted and admitted; settlement pending seal",
        "refund_tx_hash": "0xleg1",
        "tx_hash": "0xleg1",
        "refund_amount": "2.0",
        "settlement_status": "inflight",
        "refunded_at": None,
    }

    async def _get(url, *args, **kwargs):
        state["gets"] += 1
        if not state["posted"]:
            return _escrow_state()
        post_gets = state["gets"] - 1  # the entry read was get #1
        if seal_after_post_gets is not None and post_gets >= seal_after_post_gets:
            return _escrow_state(
                state="refunded",
                status="refunded",
                refunded_at="2026-12-18T00:00:00+00:00",
                refund_tx_hash="0xleg1",
            )
        # The lie a pre-#4861 node could still serve: the in-memory
        # contract reads REFUNDED from submit time while the row is
        # unmarked — no row-truth fields.
        return _escrow_state(state="refunded")

    async def _post(url, *args, **kwargs):
        state["posted"] = True
        return dict(inflight)

    client.get.side_effect = _get
    client.get_json.return_value = []
    client.post = AsyncMock(side_effect=_post)
    return client


class TestFirstRefundDuplicateFlag:
    """#4861: a first refund of a locked escrow reports the call that
    settled — ``duplicate`` only for a true replay. Row-truth fields
    (``refunded_at``/``refund_tx_hash``/``status``) are the settlement
    proof; a bare ``state == "refunded"`` is not — a pre-fix node can
    still serve it from the submit-time contract mark."""

    def test_escrow_refunded_on_chain_ignores_contract_state_lie(self):
        assert EscrowRefundRelayService._escrow_refunded_on_chain(_escrow_state(state="refunded")) is False
        assert (
            EscrowRefundRelayService._escrow_refunded_on_chain(
                _escrow_state(state="funded", refunded_at="2026-12-18T00:00:00+00:00")
            )
            is True
        )
        assert (
            EscrowRefundRelayService._escrow_refunded_on_chain(_escrow_state(state="funded", refund_tx_hash="0xleg")) is True
        )
        assert EscrowRefundRelayService._escrow_refunded_on_chain(_escrow_state(state="funded", status="refunded")) is True
        assert EscrowRefundRelayService._escrow_refunded_on_chain(_escrow_state(state="funded")) is False

    def test_first_refund_inflight_reports_settled_call(self, client, db_session, monkeypatch):
        """done_when: first refund of a locked escrow → duplicate false,
        refund_tx_hash of the call that settled, dedup row recorded."""
        headers = _actor(db_session, "c-fl-if")
        _add_job(db_session, client_id="c-fl-if", state="FAILED")
        _fast_refund_settle_poll(monkeypatch)
        mock_client = _inflight_refund_client(seal_after_post_gets=2)
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is True
        assert body["duplicate"] is False
        assert body["refund_tx_hash"] == "0xleg1"
        row = db_session.execute(select(EscrowRefundRelay).where(EscrowRefundRelay.job_id == "job_1")).scalars().first()
        assert row is not None and row.tx_hash == "0xleg1"

    def test_first_refund_inflight_unsealed_reports_pending(self, client, db_session, monkeypatch):
        """The contract-cache lie must not read as settled: a leg still
        unsealed past the wait returns the truthful inflight answer —
        duplicate false, the leg's hash, inflight markers intact."""
        headers = _actor(db_session, "c-fl-pend")
        _add_job(db_session, client_id="c-fl-pend", state="FAILED")
        _fast_refund_settle_poll(monkeypatch)
        mock_client = _inflight_refund_client(seal_after_post_gets=None)
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is False
        assert body["duplicate"] is False
        assert body["refund_tx_hash"] == "0xleg1"
        assert body["inflight"] is True
        assert body["settlement_status"] == "inflight"
        # Nothing settled — no dedup row; the next call re-drives.
        row = db_session.execute(select(EscrowRefundRelay).where(EscrowRefundRelay.job_id == "job_1")).scalars().first()
        assert row is None

    def test_unsettled_refund_answer_fails_fast_without_polling(self, client, db_session, monkeypatch):
        """A non-inflight unverified answer gets one escrow re-check — no
        settle wait, since no leg is in flight."""
        headers = _actor(db_session, "c-fl-unset")
        _add_job(db_session, client_id="c-fl-unset", state="FAILED")
        _fast_refund_settle_poll(monkeypatch)
        mock_client = AsyncMock()
        gets = {"n": 0}

        async def _get(url, *args, **kwargs):
            gets["n"] += 1
            return _escrow_state()

        mock_client.get.side_effect = _get
        mock_client.get_json.return_value = []
        mock_client.post = AsyncMock(
            return_value={
                "success": False,
                "settlement_status": "unsettled",
                "refund_tx_hash": None,
                "tx_hash": None,
                "contract_id": "0xc1",
                "message": "escrow refund could not be settled on-chain",
            }
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/refund", json=_payload(), headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is False
        assert body["duplicate"] is False
        assert gets["n"] == 2  # entry read + single re-check; no polling


def test_refund_route_registered_in_security_matrix():
    """/v1/escrow/refund must not fall to middleware deny-by-default (403 'Forbidden')."""
    from aitbc.auth.security_matrix import ROUTE_SECURITY_MATRIX, AuthLevel, get_auth_level

    assert get_auth_level("/v1/escrow/refund") == AuthLevel.ADMIN_OR_CLIENT
    assert ROUTE_SECURITY_MATRIX["/v1/escrow/refund"] == AuthLevel.ADMIN_OR_CLIENT
