"""#5253 Part B pins: automatic coin grants require wallet-key proof.

Operator decision (24 Dec, on the issue): "Require a signature." The hub
approves or pays automatically only if the caller proved it holds the key of
the wallet that gets the coins; every other request is recorded and waits
for manual approval. The proofs that exist today: the signed X-Agent-*
headers and the agent login with a wallet.

The nine cases are the auditor's table verbatim. Signatures are real, over
made-up keys; agents register through the real routes, so the registry
binding the verifier consults is the real one too.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from eth_account import Account
from fastapi.testclient import TestClient

from aitbc.crypto.agent_envelope import (
    identity_claim,
    request_body_digest,
    request_claim,
    sign_identity_claim,
    sign_request_claim,
)

from agent_app.routers import agents as agents_router
from agent_app.services import agent_auth as agent_auth_svc
from agent_app.services import nonce_store
from agent_app.routing.agent_discovery import AgentRegistry

from .conftest import API_KEY, PAYOUT

HONEST_KEY = "0x" + "42" * 32
HONEST = Account.from_key(HONEST_KEY)
STRANGER_KEY = "0x" + "43" * 32
STRANGER = Account.from_key(STRANGER_KEY)
SECOND_KEY = "0x" + "44" * 32  # same wallet as HONEST — see below


def _signed_headers(agent_id: str, account, *, method: str, path: str, body: bytes) -> dict[str, str]:
    ts = datetime.now(UTC).isoformat()
    nc = uuid4().hex
    claim = request_claim(
        agent_id=agent_id,
        timestamp=ts,
        nonce=nc,
        method=method,
        path=path,
        body_sha256=request_body_digest(body),
    )
    return {
        "X-Agent-Id": agent_id,
        "X-Agent-Timestamp": ts,
        "X-Agent-Nonce": nc,
        "X-Agent-Signature": sign_request_claim(claim, account.key.hex()),
    }


REGISTER_PATH = "/api/v1/agent/coin-requests/register"


def _register(client, *, key: str | None = API_KEY, sign: tuple[str, object] | None = None, **overrides):
    """POST /register exactly as the wire carries it — the signature covers
    the precise body bytes, so the JSON is serialized once and reused."""
    body = {
        "request_id": f"req-{uuid4().hex[:8]}",
        "sender": "agent-alpha",
        "amount": PAYOUT,
        "wallet_address": HONEST.address,
    }
    body.update(overrides)
    payload = json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["x-api-key"] = key
    if sign is not None:
        agent_id, account = sign
        headers.update(_signed_headers(agent_id, account, method="POST", path=REGISTER_PATH, body=payload))
    return client.post(REGISTER_PATH, content=payload, headers=headers)


def _registration_fields(agent_id: str, account, nonce: str) -> dict:
    registered_at = datetime.now(UTC).isoformat()
    claim = identity_claim(
        agent_id=agent_id,
        identity_address=account.address,
        chain_id="ait-test-chain",
        nonce=nonce,
        registered_at=registered_at,
    )
    return {
        "identity_address": account.address,
        "identity_proof": sign_identity_claim(claim, account.key.hex()),
        "identity_nonce": nonce,
        "registered_at": registered_at,
        "chain_id": "ait-test-chain",
    }


def _register_bound(client: TestClient, agent_id: str, account) -> None:
    resp = client.post(f"/v1/agents/nonce?agent_id={agent_id}")
    if resp.status_code != 200:
        resp = client.get(f"/v1/agents/nonce?agent_id={agent_id}")
    nonce = resp.json()["nonce"]
    r = client.post(
        "/v1/agents/register",
        json={"agent_id": agent_id, "agent_type": "worker", **_registration_fields(agent_id, account, nonce)},
    )
    assert r.status_code == 200, r.text


@pytest.fixture(autouse=True)
def _clear_nonce_store():
    nonce_store.get_nonce_store()._memory.clear()
    yield
    nonce_store.get_nonce_store()._memory.clear()


@pytest.fixture
def client(monkeypatch, bare_client):
    """The coin-requests router plus the real agent registry, so signed
    headers resolve against real cryptographic bindings."""
    registry = AgentRegistry()
    fake_state = MagicMock(agent_registry=registry)
    monkeypatch.setattr(agent_auth_svc, "state", fake_state)
    # the registry must also answer the coin-policy binding probe truthfully —
    # the suite-wide stub says every wallet is bound, which is fine here: the
    # pin's subject is the proof rule, not the binding rule.
    app = bare_client.app
    app.include_router(agents_router.router, prefix="/v1")
    monkeypatch.setattr(agents_router, "state", fake_state)
    client = TestClient(app)
    client.registry = registry  # type: ignore[attr-defined]
    return client


# --- The auditor's table ----------------------------------------------------------------


def test_p1_honest_agent_signs_approved_control(client) -> None:
    """Case 1: honest agent signs (control) → approved."""
    _register_bound(client, "honest-agent", HONEST)
    r = _register(client, sender="honest-agent", sign=("honest-agent", HONEST))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved", r.json()


def test_p2_unsigned_request_waits(client) -> None:
    """Case 2: request without a signature → waits."""
    _register_bound(client, "honest-agent", HONEST)
    r = _register(client, sender="honest-agent", wallet_address=HONEST.address)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending", r.json()
    assert "prove" in r.json()["reason"]


def test_p3_twelve_invented_names_one_wallet_unsigned_zero_approved(client) -> None:
    """Case 3: 12 invented names, one registered wallet, no signature → 0 approved."""
    _register_bound(client, "honest-agent", HONEST)
    approved = 0
    for i in range(12):
        r = _register(client, sender=f"invented-{i}", wallet_address=HONEST.address)
        assert r.status_code == 200, r.text
        if r.json()["status"] == "approved":
            approved += 1
    assert approved == 0, f"invented names must never auto-approve — {approved} did"


def test_p4_stranger_squat_then_honest_signs_honest_approved(client) -> None:
    """Case 4: a stranger names the honest agent's wallet 12 times, then the
    honest agent signs → the honest agent is approved."""
    _register_bound(client, "honest-agent", HONEST)
    for i in range(12):
        _register(client, sender=f"squatter-{i}", wallet_address=HONEST.address)
    r = _register(client, sender="honest-agent", sign=("honest-agent", HONEST))
    assert r.json()["status"] == "approved", f"a stranger's unproven rows must not squat the honest wallet: {r.json()}"


def test_p5_stranger_signs_with_own_key_waits(client) -> None:
    """Case 5: a stranger names the honest agent but signs with their own key → waits.

    The signature verifies against the stranger's own registry binding, so
    the principal is the stranger — naming 'honest-agent' as sender is a
    422 contradiction; and even naming themselves with the honest wallet is.
    Either way nothing is approved."""
    _register_bound(client, "honest-agent", HONEST)
    _register_bound(client, "stranger", STRANGER)
    r = _register(client, sender="honest-agent", wallet_address=HONEST.address, sign=("stranger", STRANGER))
    assert r.status_code == 422, f"naming another agent while signed must be refused: {r.status_code}"
    # and signing with their own key while naming the honest WALLET contradicts too
    r2 = _register(client, sender="stranger", wallet_address=HONEST.address, sign=("stranger", STRANGER))
    assert r2.status_code == 422, f"naming another wallet while signed must be refused: {r2.status_code}"


def test_p6_walletless_login_is_not_proof(client, monkeypatch) -> None:
    """Case 6: a login without a wallet names the honest agent's wallet → waits;
    the honest agent signing afterwards is approved.

    'Being logged in is not enough' — a principal that carries no wallet
    proves nothing about the payout address. The walletless principal is
    shaped exactly like the operator-minted logins the auditor names."""
    _register_bound(client, "honest-agent", HONEST)
    from agent_app.services.agent_auth import AgentPrincipal

    async def walletless(request):
        return AgentPrincipal(agent_id="operator-minted-login", wallet=None, auth_type="jwt")

    original_resolver = agent_auth_svc.resolve_request_principal
    monkeypatch.setattr(agent_auth_svc, "resolve_request_principal", walletless)
    r = _register(client, sender="operator-minted-login", wallet_address=HONEST.address)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending", f"a walletless login is not proof: {r.json()}"
    # the honest agent signing afterwards is still approved — the unproven
    # row counts only for its exact pair, never against the victim wallet
    monkeypatch.setattr(agent_auth_svc, "resolve_request_principal", original_resolver)
    r2 = _register(client, sender="honest-agent", sign=("honest-agent", HONEST))
    assert r2.json()["status"] == "approved", r2.json()


def test_p7_same_wallet_two_agent_names_one_grant(client) -> None:
    """Case 7: the same wallet signs three times, once under a second agent
    name → 1 approved."""
    _register_bound(client, "agent-one", HONEST)
    _register_bound(client, "agent-two", HONEST)  # same wallet, second name
    statuses = []
    for _i in range(2):
        r = _register(client, sender="agent-one", sign=("agent-one", HONEST))
        statuses.append(r.json()["status"])
    r = _register(client, sender="agent-two", sign=("agent-two", HONEST))
    statuses.append(r.json()["status"])
    assert statuses.count("approved") == 1, f"one wallet, one grant, whatever the name: {statuses}"


def test_p8_rule_does_not_depend_on_signature_mode(client, monkeypatch) -> None:
    """Watch-point: the rule must not depend on AGENT_MSG_SIGNATURE_MODE —
    unsigned requests wait in enforce, advisory AND disabled alike."""
    _register_bound(client, "honest-agent", HONEST)
    from agent_app.config import settings

    for mode in ("enforce", "advisory", "disabled"):
        monkeypatch.setattr(settings, "agent_msg_signature_mode", mode)
        r = _register(client, sender=f"anon-{mode}", wallet_address=HONEST.address)
        assert r.json()["status"] == "pending", f"mode={mode}: unsigned must wait — {r.json()}"


def test_p9_wrong_signature_treated_like_no_signature(client) -> None:
    """Watch-point: a present but wrong signature is treated like no
    signature at all — the request waits, it is not a hard error."""
    _register_bound(client, "honest-agent", HONEST)
    # sign with the stranger's key but claim to be honest-agent — the
    # signature never verifies against the honest binding, so no principal
    # resolves; the row must wait, exactly like an unsigned one.
    r = _register(client, sender="honest-agent", wallet_address=HONEST.address, sign=("honest-agent", STRANGER))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending", f"wrong key = no proof: {r.json()}"
