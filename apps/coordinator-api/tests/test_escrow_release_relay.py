"""Tests for POST /v1/escrow/release (ESCROW-RELEASE-1).

The relay forwards ``{job_id, amount, job_tx_hash}`` to the settlement
node's ``/rpc/escrow/{job_id}/release`` — a route the node signs itself
and that carries no caller auth — so these tests pin the JWT-side ruling:
the on-chain escrow's ``buyer`` must equal the wallet bound to the JWT
subject (admin exempt), the amount is bounded by the escrow's locked
amount, replays return the stored tx_hash without a second chain call, and
chain failures map 4xx → same code / else → 502. The chain call now also
carries the settlement credential as ``X-Settlement-Key`` (#1917) — the
route additionally requires it on top of ``X-API-Key``. The chain client
is stubbed — no live calls.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
from sqlmodel import Session, select

from aitbc.auth import create_access_token
from aitbc.exceptions import NetworkError

from coordinator_api.contexts.infrastructure.domain.user import User, Wallet
from coordinator_api.contexts.payments.domain.escrow_release_relay import EscrowReleaseRelay
from coordinator_api.contexts.payments.services.escrow_release_relay import EscrowReleaseRelayService

BUYER = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"
OTHER_BUYER = "0x11cD222222eF3496344cFA78fe025c3B48Caf435"
PROVIDER = "0xF4924759508E420eeD947BD33326731B11c4B7Df"

PATCH_TARGET = "coordinator_api.contexts.payments.services.escrow_release_relay.AsyncAITBCHTTPClient"


def _payload(job_id: str = "mkt_job_1", amount: str = "2.0") -> dict:
    return {"job_id": job_id, "amount": amount, "job_tx_hash": "0xjobtx"}


def _escrow_state(
    buyer: str = BUYER,
    state: str = "funded",
    amount: str = "2.0",
    **extra,
) -> dict:
    escrow = {
        "job_id": "mkt_job_1",
        "contract_id": "0xc1",
        "state": state,
        "buyer": buyer,
        "provider": PROVIDER,
        "amount": amount,
        "released_at": None,
        "refunded_at": None,
        "release_tx_hash": None,
    }
    escrow.update(extra)
    return escrow


def _bind_wallet(db_session: Session, user_id: str, address: str) -> None:
    if db_session.get(User, user_id) is None:
        db_session.add(User(id=user_id, email=f"{user_id}@example.com", username=user_id))
    db_session.add(Wallet(user_id=user_id, address=address.lower()))
    db_session.commit()


def _token(sub: str, role: str = "client") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(sub, role)}"}


def _chain_client_mock(
    escrow: dict | None = None,
    release: dict | None = None,
    side_effect: Exception | None = None,
    get_side_effect: Exception | None = None,
):
    client = AsyncMock()
    # #3009: the node marks the escrow released at release-submit time, so
    # the default fixture flips to a released escrow after a settled release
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
                    "state": "released",
                    "released_at": "2026-10-27T00:00:00+00:00",
                    "release_tx_hash": settled["hash"],
                }
            )
        return payload

    client.get.side_effect = _get
    release_payload = release or {"success": True, "tx_hash": "0xrel1", "contract_id": "0xc1"}

    async def _post(url, *args, **kwargs):
        if side_effect is not None:
            raise side_effect
        if isinstance(release_payload, dict) and release_payload.get("success") is True and release_payload.get("tx_hash"):
            settled["done"] = True
            settled["hash"] = release_payload["tx_hash"]
        return release_payload

    client.post = AsyncMock(side_effect=_post)
    return client


def _network_error(status_code: int, detail: str | None = None, method: str = "POST") -> NetworkError:
    request = httpx.Request(method, "http://node.invalid/rpc/escrow/x")
    response = httpx.Response(status_code, json={"detail": detail} if detail else {}, request=request)
    http_error = httpx.HTTPStatusError(f"status {status_code}", request=request, response=response)
    error = NetworkError(f"{method} request failed")
    error.__cause__ = http_error
    return error


class TestEscrowReleaseRelay:
    def test_release_happy_path(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["tx_hash"] == "0xrel1"
        # Escrow row was read for the buyer binding, then the release posted.
        mock_client.get.assert_called_once()
        assert "/rpc/escrow/mkt_job_1" in mock_client.get.call_args.args[0]
        assert "/rpc/escrow/mkt_job_1/release" in mock_client.post.call_args.args[0]
        sent = mock_client.post.call_args.kwargs["json"]
        assert sent == {"amount": "2.0", "job_tx_hash": "0xjobtx"}

    def test_release_forwards_settlement_key(self, client, db_session, monkeypatch):
        """#1917: the chain release route requires X-Settlement-Key in
        addition to X-API-Key; the relay must forward the configured
        BLOCKCHAIN_RPC_SETTLEMENT_API_KEY."""
        from coordinator_api.config import settings

        monkeypatch.setattr(settings, "blockchain_rpc_settlement_api_key", "settle-test-key")
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        assert mock_client.post.call_args.kwargs["headers"] == {"X-Settlement-Key": "settle-test-key"}

    def test_release_no_settlement_key_sends_no_header(self, client, db_session, monkeypatch):
        """Unconfigured settlement key → empty headers; the chain then
        refuses (fail-closed), which is the intended behaviour."""
        from coordinator_api.config import settings

        monkeypatch.setattr(settings, "blockchain_rpc_settlement_api_key", "")
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        assert mock_client.post.call_args.kwargs["headers"] == {}

    def test_release_buyer_mismatch_forbidden(self, client, db_session):
        _bind_wallet(db_session, "client-1", OTHER_BUYER)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 403
        mock_client.post.assert_not_called()

    def test_release_no_bound_wallet_forbidden(self, client):
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("walletless-user"))
        assert resp.status_code == 403
        mock_client.post.assert_not_called()

    def test_release_amount_over_lock_rejected(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(escrow=_escrow_state(amount="1.0"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(amount="1.5"), headers=_token("client-1"))
        assert resp.status_code == 400
        assert "locked amount" in resp.json()["detail"]
        mock_client.post.assert_not_called()

    def test_release_replay_returns_stored_tx(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(release={"success": True, "tx_hash": "0xrel9", "contract_id": "0xc1"})
        with patch(PATCH_TARGET, return_value=mock_client):
            first = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
            second = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert first.status_code == second.status_code == 200
        assert second.json()["tx_hash"] == "0xrel9"
        assert second.json()["duplicate"] is True
        assert mock_client.post.call_count == 1
        # The replay re-reads the escrow for the ownership check (which runs
        # before dedup) but never re-posts the release.
        assert mock_client.get.call_count == 2

    def test_release_dead_stored_hash_redrives_replacement(self, client, db_session):
        """#3009: stored tx_hash + escrow state proving the attempt dead
        (apply-rejected, node record demoted back to funded) → the relay
        must re-drive a replacement release, never replay the corpse."""
        _bind_wallet(db_session, "client-1", BUYER)
        db_session.add(EscrowReleaseRelay(client_id="client-1", job_id="mkt_job_1", tx_hash="0xdead", contract_id="0xc1"))
        db_session.commit()
        mock_client = _chain_client_mock(release={"success": True, "tx_hash": "0xnew", "contract_id": "0xc1"})
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text if hasattr(resp, "text") else resp
        assert resp.json()["tx_hash"] == "0xnew"
        assert resp.json()["duplicate"] is False
        assert "/rpc/escrow/mkt_job_1/release" in mock_client.post.call_args.args[0]
        row = db_session.execute(select(EscrowReleaseRelay).where(EscrowReleaseRelay.job_id == "mkt_job_1")).scalars().first()
        assert row is not None and row.tx_hash == "0xnew"

    def test_release_stale_stored_hash_repairs_from_chain_state(self, client, db_session):
        """#3009: stored tx_hash + escrow released under a DIFFERENT hash →
        the chain's release_tx_hash is authoritative; the cache is repaired,
        no second release POST."""
        _bind_wallet(db_session, "client-1", BUYER)
        db_session.add(EscrowReleaseRelay(client_id="client-1", job_id="mkt_job_1", tx_hash="0xdead", contract_id="0xc1"))
        db_session.commit()
        mock_client = _chain_client_mock(
            escrow=_escrow_state(state="released", released_at="2026-10-27T00:00:00", release_tx_hash="0xsealed")
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["tx_hash"] == "0xsealed"
        assert resp.json()["duplicate"] is True
        mock_client.post.assert_not_called()
        row = db_session.execute(select(EscrowReleaseRelay).where(EscrowReleaseRelay.job_id == "mkt_job_1")).scalars().first()
        assert row is not None and row.tx_hash == "0xsealed"

    def test_release_stored_hash_replays_while_escrow_released(self, client, db_session):
        """#3009 other direction: stored tx_hash + escrow still released
        (pending or confirmed — the node marks released_at at submission)
        → the stored result returns, no second chain call, no double-release."""
        _bind_wallet(db_session, "client-1", BUYER)
        db_session.add(EscrowReleaseRelay(client_id="client-1", job_id="mkt_job_1", tx_hash="0xlive", contract_id="0xc1"))
        db_session.commit()
        mock_client = _chain_client_mock(
            escrow=_escrow_state(state="released", released_at="2026-10-27T00:00:00", release_tx_hash="0xlive")
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["tx_hash"] == "0xlive"
        assert resp.json()["duplicate"] is True
        mock_client.post.assert_not_called()
        row = db_session.execute(select(EscrowReleaseRelay).where(EscrowReleaseRelay.job_id == "mkt_job_1")).scalars().first()
        assert row is not None and row.tx_hash == "0xlive"

    def test_release_already_released_on_chain(self, client, db_session):
        """An escrow the chain already released returns its tx without a
        release POST — cross-caller dedup for a retry after a lost reply."""
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(
            escrow=_escrow_state(state="released", released_at="2026-10-27T00:00:00", release_tx_hash="0xoldrel")
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200
        assert resp.json()["tx_hash"] == "0xoldrel"
        assert resp.json()["duplicate"] is True
        mock_client.post.assert_not_called()
        # The dedup row was stored so the next replay needs no chain call.
        row = db_session.execute(select(EscrowReleaseRelay).where(EscrowReleaseRelay.job_id == "mkt_job_1")).scalars().first()
        assert row is not None and row.tx_hash == "0xoldrel"

    def test_release_refunded_escrow_conflict(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(escrow=_escrow_state(state="refunded", refunded_at="2026-10-27T00:00:00"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 409
        mock_client.post.assert_not_called()

    def test_release_admin_any_buyer(self, client, db_session):
        mock_client = _chain_client_mock(release={"success": True, "tx_hash": "0xadmin", "contract_id": "0xc1"})
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post(
                "/v1/escrow/release",
                json=_payload(job_id="mkt_admin_1", amount="999"),
                headers=_token("operator", role="admin"),
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["tx_hash"] == "0xadmin"

    def test_release_escrow_not_found_passthrough(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(get_side_effect=_network_error(404, "No escrow found for job_id=nope", method="GET"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(job_id="nope"), headers=_token("client-1"))
        assert resp.status_code == 404
        mock_client.post.assert_not_called()

    def test_release_chain_4xx_passthrough(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(side_effect=_network_error(409, "Escrow is not locked"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(job_id="mkt_4xx"), headers=_token("client-1"))
        assert resp.status_code == 409
        assert resp.json()["detail"] == "Escrow is not locked"

    def test_release_chain_5xx_is_502(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(side_effect=_network_error(503, "EscrowManager not initialised"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(job_id="mkt_5xx"), headers=_token("client-1"))
        assert resp.status_code == 502

    def test_release_chain_timeout_is_502(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(side_effect=NetworkError("POST request failed: timeout"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(job_id="mkt_to"), headers=_token("client-1"))
        assert resp.status_code == 502

    def test_release_escrow_lookup_5xx_is_502(self, client, db_session):
        """A failed escrow read must fail closed — the buyer binding cannot
        be checked, so the release must not be attempted."""
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(get_side_effect=NetworkError("GET request failed: timeout"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(job_id="mkt_getdown"), headers=_token("client-1"))
        assert resp.status_code == 502
        mock_client.post.assert_not_called()

    def test_release_row_persisted(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(release={"success": True, "tx_hash": "0xrow", "contract_id": "0xc9"})
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(job_id="mkt_row"), headers=_token("client-1"))
        assert resp.status_code == 200
        row = db_session.execute(select(EscrowReleaseRelay).where(EscrowReleaseRelay.job_id == "mkt_row")).scalars().first()
        assert row is not None
        assert row.client_id == "client-1"
        assert row.tx_hash == "0xrow"
        assert row.contract_id == "0xc9"

    def test_dedup_result_requires_ownership(self, client, db_session):
        """A caller who knows the job_id but isn't the buyer must 403 —
        even when a relay row already exists (ownership runs before dedup).
        """
        db_session.add(
            EscrowReleaseRelay(
                client_id="other-client",
                job_id="mkt_job_1",
                tx_hash="0xstored",
                contract_id="0xc1",
            )
        )
        db_session.commit()
        _bind_wallet(db_session, "client-1", OTHER_BUYER)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 403

    def test_concurrent_duplicate_insert_returns_stored_not_500(self, client, db_session):
        """Loser of a same-job_id insert race gets the stored result, not a 500.

        The winning row must NOT exist when the dedup select runs (or the
        test never reaches the insert path). It lands inside the patched
        commit() via an independent connection — simulating the concurrent
        insert — just before the unique-violation error is raised.
        """
        _bind_wallet(db_session, "client-1", BUYER)

        def racy_commit():
            # The other client lands first — committed on a SEPARATE
            # connection so the service session's rollback cannot remove it.
            engine = db_session.get_bind()
            with engine.begin() as conn:
                conn.execute(
                    EscrowReleaseRelay.__table__.insert().values(
                        client_id="other-client", job_id="mkt_job_1", tx_hash="0xwinner", contract_id="0xc1"
                    )
                )
            from sqlalchemy.exc import IntegrityError

            raise IntegrityError("INSERT", {}, Exception("unique job_id"))

        mock_client = _chain_client_mock()
        with patch.object(db_session, "commit", side_effect=racy_commit), patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["tx_hash"] == "0xwinner"
        assert resp.json()["duplicate"] is True


def _fast_settle_poll(monkeypatch) -> None:
    """Shrink the #4856 settle-wait so pins don't sleep for real."""
    monkeypatch.setattr("coordinator_api.contexts.payments.services.escrow_release_relay._RELEASE_SETTLE_WAIT_SECONDS", 0.3)
    monkeypatch.setattr("coordinator_api.contexts.payments.services.escrow_release_relay._RELEASE_SETTLE_POLL_SECONDS", 0.01)


def _inflight_release_client(*, seal_after_post_gets: int | None, released_amount: str = "1.95"):
    """Chain mock for #4856: the release POST answers the #4491 inflight
    payload; the escrow GET then serves the contract-cache lie —
    ``state: "released"`` with unmarked row fields — until
    ``seal_after_post_gets`` reads after the POST have passed, when the
    row promotes with the sealed leg's hash. ``None`` = never seals."""
    client = AsyncMock()
    state = {"gets": 0, "posted": False}

    inflight = {
        "success": False,
        "inflight": True,
        "contract_id": "0xc1",
        "job_id": "mkt_job_1",
        "message": "escrow release leg submitted and admitted; settlement pending seal",
        "released_amount": "0",
        "refunded_amount": "0",
        "refund_tx_hash": None,
        "tx_hash": "0xleg1",
        "leg_amount": released_amount,
        "settlement_status": "inflight",
        "released_at": None,
    }

    async def _get(url, *args, **kwargs):
        state["gets"] += 1
        if not state["posted"]:
            return _escrow_state(state="funded", status="locked")
        post_gets = state["gets"] - 1  # the entry read was get #1
        if seal_after_post_gets is not None and post_gets >= seal_after_post_gets:
            return _escrow_state(
                state="released",
                status="released",
                released_at="2026-12-18T00:00:00+00:00",
                release_tx_hash="0xleg1",
                released_amount=released_amount,
            )
        # The lie: the in-memory contract reads RELEASED from submit time
        # while the row is still unmarked.
        return _escrow_state(state="released", status="locked")

    async def _post(url, *args, **kwargs):
        state["posted"] = True
        return dict(inflight)

    client.get.side_effect = _get
    client.post = AsyncMock(side_effect=_post)
    return client


class TestFirstReleaseDuplicateFlag:
    """#4856: a first release of a locked escrow reports the call that
    settled — ``duplicate`` only for a true replay. The node's in-memory
    contract reads RELEASED from release-submit time, so the escrow GET's
    ``state`` alone is not settlement proof; the row fields are."""

    def test_settled_on_chain_ignores_contract_state_lie(self):
        assert EscrowReleaseRelayService._escrow_settled_on_chain(_escrow_state(state="released", status="locked")) is False
        assert (
            EscrowReleaseRelayService._escrow_settled_on_chain(
                _escrow_state(state="funded", released_at="2026-12-18T00:00:00+00:00")
            )
            is True
        )
        assert (
            EscrowReleaseRelayService._escrow_settled_on_chain(_escrow_state(state="funded", release_tx_hash="0xleg")) is True
        )
        assert EscrowReleaseRelayService._escrow_settled_on_chain(_escrow_state(state="funded", status="released")) is True
        assert EscrowReleaseRelayService._escrow_settled_on_chain(_escrow_state(state="funded")) is False

    def test_first_release_inflight_reports_settled_call(self, client, db_session, monkeypatch):
        """done_when: first release of a locked escrow → duplicate false,
        tx_hash + released_amount of the call that settled."""
        _bind_wallet(db_session, "client-1", BUYER)
        _fast_settle_poll(monkeypatch)
        mock_client = _inflight_release_client(seal_after_post_gets=2)
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is True
        assert body["duplicate"] is False
        assert body["tx_hash"] == "0xleg1"
        assert body["released_amount"] == "1.95"
        row = db_session.execute(select(EscrowReleaseRelay).where(EscrowReleaseRelay.job_id == "mkt_job_1")).scalars().first()
        assert row is not None and row.tx_hash == "0xleg1"

    def test_first_release_inflight_unsealed_reports_pending(self, client, db_session, monkeypatch):
        """The contract-cache lie must not read as settled: a leg still
        unsealed past the wait returns the truthful inflight answer —
        duplicate false, the leg's tx_hash, inflight markers intact."""
        _bind_wallet(db_session, "client-1", BUYER)
        _fast_settle_poll(monkeypatch)
        mock_client = _inflight_release_client(seal_after_post_gets=None)
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is False
        assert body["duplicate"] is False
        assert body["tx_hash"] == "0xleg1"
        assert body["inflight"] is True
        assert body["settlement_status"] == "inflight"
        # Nothing settled — no dedup row; the next call re-drives.
        row = db_session.execute(select(EscrowReleaseRelay).where(EscrowReleaseRelay.job_id == "mkt_job_1")).scalars().first()
        assert row is None

    def test_unsettled_answer_fails_fast_without_polling(self, client, db_session, monkeypatch):
        """A non-inflight unverified answer gets one escrow re-check — no
        settle wait, since no leg is in flight."""
        _bind_wallet(db_session, "client-1", BUYER)
        _fast_settle_poll(monkeypatch)
        mock_client = AsyncMock()
        gets = {"n": 0}

        async def _get(url, *args, **kwargs):
            gets["n"] += 1
            return _escrow_state(state="funded", status="locked")

        mock_client.get.side_effect = _get
        mock_client.post = AsyncMock(
            return_value={
                "success": False,
                "settlement_status": "unsettled",
                "tx_hash": None,
                "contract_id": "0xc1",
                "message": "escrow release could not be settled on-chain",
            }
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is False
        assert body["duplicate"] is False
        assert gets["n"] == 2  # entry read + single re-check; no polling

    def test_replay_reports_filled_amounts(self, client, db_session):
        """A true replay still answers duplicate — now with the settled
        amounts filled from the escrow read (#4856)."""
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(
            escrow=_escrow_state(
                state="released",
                status="released",
                released_at="2026-10-27T00:00:00+00:00",
                release_tx_hash="0xoldrel",
                released_amount="1.95",
            )
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["duplicate"] is True
        assert body["tx_hash"] == "0xoldrel"
        assert body["released_amount"] == "1.95"
        mock_client.post.assert_not_called()


class TestNonAdminAmountPolicy:
    """#1912: a non-admin caller may only name the escrow's FULL locked
    amount — the chain treats ``amount`` as billed and refunds the
    remainder to the buyer, so a dust amount underpays the provider while
    ``released_at`` blocks any alarm. Partial releases are admin-only."""

    def test_dust_amount_rejected(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post(
                "/v1/escrow/release",
                json=_payload(amount="0.00000001"),
                headers=_token("client-1"),
            )
        assert resp.status_code == 400
        assert "full locked amount" in resp.json()["detail"]
        mock_client.post.assert_not_called()

    def test_partial_amount_rejected(self, client, db_session):
        """Any amount below the lock is refused — not just dust."""
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post(
                "/v1/escrow/release",
                json=_payload(amount="1.0"),  # lock is 2.0
                headers=_token("client-1"),
            )
        assert resp.status_code == 400
        mock_client.post.assert_not_called()

    def test_full_lock_amount_accepted(self, client, db_session):
        """Naming exactly the locked amount is equivalent to omitting it —
        the CLI resolves and sends the lock, so this must keep working."""
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(amount="2.0"), headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        sent = mock_client.post.call_args.kwargs["json"]
        assert sent["amount"] == "2.0"

    def test_unreadable_lock_amount_fails_closed(self, client, db_session):
        """If the escrow row's amount can't be parsed, a provided amount
        must be refused — the chain would honor a partial."""
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(escrow=_escrow_state(amount="not-a-number"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json=_payload(), headers=_token("client-1"))
        assert resp.status_code == 400
        mock_client.post.assert_not_called()

    def test_admin_partial_amount_still_forwarded(self, client, db_session):
        """Admin/ops keeps the partial-release tool (bounded by the lock)."""
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post(
                "/v1/escrow/release",
                json=_payload(job_id="mkt_admin_partial", amount="0.5"),
                headers=_token("operator", role="admin"),
            )
        assert resp.status_code == 200, resp.text
        sent = mock_client.post.call_args.kwargs["json"]
        assert sent["amount"] == "0.5"


def test_release_route_registered_in_security_matrix():
    """/v1/escrow/release must not fall to middleware deny-by-default (403 'Forbidden')."""
    from aitbc.auth.security_matrix import ROUTE_SECURITY_MATRIX, AuthLevel, get_auth_level

    assert get_auth_level("/v1/escrow/release") == AuthLevel.ADMIN_OR_CLIENT
    assert ROUTE_SECURITY_MATRIX["/v1/escrow/release"] == AuthLevel.ADMIN_OR_CLIENT


class TestOmittedAmount:
    """Directors ruling on #469: an omitted amount releases the full lock
    — ownership and dedup still run before the amount is derived."""

    def test_omitted_amount_releases_full_lock(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock()
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json={"job_id": "mkt_job_1"}, headers=_token("client-1"))
        assert resp.status_code == 200, resp.text
        # Forwarded body carries NO amount — the chain pays the whole lock.
        posted = mock_client.post.call_args.kwargs.get("json") or mock_client.post.call_args[1].get("json", {})
        assert "amount" not in posted

    def test_omitted_amount_still_requires_buyer(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(escrow=_escrow_state(buyer="0xSomebodyElse"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json={"job_id": "mkt_job_1"}, headers=_token("client-1"))
        assert resp.status_code == 403

    def test_omitted_amount_on_refunded_escrow_is_409(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        mock_client = _chain_client_mock(escrow=_escrow_state(state="refunded"))
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json={"job_id": "mkt_job_1"}, headers=_token("client-1"))
        assert resp.status_code == 409

    def test_omitted_amount_replay_returns_stored(self, client, db_session):
        _bind_wallet(db_session, "client-1", BUYER)
        db_session.add(EscrowReleaseRelay(client_id="client-1", job_id="mkt_job_1", tx_hash="0xearlier", contract_id="0xc1"))
        db_session.commit()
        mock_client = _chain_client_mock(
            escrow=_escrow_state(
                state="released",
                released_at="2026-10-27T00:00:00+00:00",
                release_tx_hash="0xearlier",
            )
        )
        with patch(PATCH_TARGET, return_value=mock_client):
            resp = client.post("/v1/escrow/release", json={"job_id": "mkt_job_1"}, headers=_token("client-1"))
        assert resp.status_code == 200
        assert resp.json()["tx_hash"] == "0xearlier"
        assert mock_client.post.call_count == 0
