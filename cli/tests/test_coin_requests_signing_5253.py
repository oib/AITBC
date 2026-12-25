"""#5253 pins: the CLI proves key-holding of the receiving wallet.

Operator decision (24 Dec): automatic approval requires the caller to prove
it holds the receiving wallet. The follower-side half of the rule is that
``aitbc coin-requests request`` signs the registration (and the execute that
follows an approval) with the receiving wallet's own key, naming the sender
as the agent id — the hub binds that name to the wallet at registration, so
the signature is the proof.

Pins:
  p1  the register POST carries the X-Agent-* headers, signed by the
      receiving wallet's key, covering the exact wire bytes
  p2  the header agent id is the sender — the registered-name contract
  p3  the auto-execute POST is signed the same way
  p4  a signature minted over a different body does not verify (the bytes
      on the wire are the bytes that were signed)
"""

from __future__ import annotations

import json

from eth_account import Account

from aitbc.crypto.agent_envelope import request_body_digest, request_claim

ACCOUNT = Account.from_key("0x" + "42" * 32)


import pytest
from click.testing import CliRunner


@pytest.fixture
def runner():
    return CliRunner()


def _invoke(runner, monkeypatch, capture):
    import aitbc_cli.commands.coin_requests as cr_mod

    monkeypatch.setattr(cr_mod, "_read_wallet_address", lambda ctx, w: ACCOUNT.address)
    monkeypatch.setattr(cr_mod, "_agent_api_base", lambda: "http://hub:8107/api/v1/agent")
    monkeypatch.setenv("FOLLOWER_API_KEY", "k")
    monkeypatch.setattr(cr_mod, "load_wallet_for_payment", lambda *a, **kw: (ACCOUNT.address, ACCOUNT.key.hex(), "w"))

    import requests as req_mod

    class FakeResponse:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    def fake_post(url, data=None, headers=None, timeout=None, **kw):
        capture.append({"url": url, "data": data, "headers": headers})
        if url.endswith("/register"):
            return FakeResponse({"status": "approved", "reason": "first grant", "expires_at": None})
        return FakeResponse({"tx_hash": "0x" + "ee" * 32})

    monkeypatch.setattr(req_mod, "post", fake_post)
    monkeypatch.setattr(cr_mod, "_record_local_request", lambda *a, **kw: None)

    class _NoopSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def query(self, *a, **kw):
            class Q:
                def filter(self, *a, **kw):
                    return self

                def first(self):
                    return None

            return Q()

        def add(self, *a, **kw):
            pass

        def commit(self):
            pass

    monkeypatch.setattr(cr_mod, "init_db", lambda *a, **kw: None)
    monkeypatch.setattr(cr_mod, "get_db_session", lambda: _NoopSession())

    import aitbc_cli.commands.coin_requests as cr

    result = runner.invoke(
        cr.coin_requests,
        obj={"output_format": "table"},
        args=["request", "--wallet", "w", "--sender", "agent-alpha", "--yes"],
    )
    assert result.exit_code == 0, result.output
    return capture


def _verify(headers, body: bytes, path: str) -> bool:
    """The hub-side check: the signature verifies over the claim for these
    exact bytes, and the signer is the receiving wallet."""
    from aitbc.crypto.agent_envelope import verify_request_claim

    claim = request_claim(
        agent_id=headers["X-Agent-Id"],
        timestamp=headers["X-Agent-Timestamp"],
        nonce=headers["X-Agent-Nonce"],
        method="POST",
        path=path,
        body_sha256=request_body_digest(body),
    )
    return verify_request_claim(claim, headers["X-Agent-Signature"], ACCOUNT.address)


def test_p1_register_post_is_signed_by_the_receiving_wallet(runner, monkeypatch) -> None:
    capture = _invoke(runner, monkeypatch, [])
    register = next(c for c in capture if c["url"].endswith("/register"))
    headers = register["headers"]
    for h in ("X-Agent-Id", "X-Agent-Signature", "X-Agent-Timestamp", "X-Agent-Nonce"):
        assert h in headers, f"missing {h}"
    assert _verify(headers, register["data"], "/api/v1/agent/coin-requests/register")


def test_p2_the_header_agent_id_is_the_sender(runner, monkeypatch) -> None:
    capture = _invoke(runner, monkeypatch, [])
    register = next(c for c in capture if c["url"].endswith("/register"))
    assert register["headers"]["X-Agent-Id"] == "agent-alpha"
    body = json.loads(register["data"].decode())
    assert body["sender"] == "agent-alpha"


def test_p3_the_auto_execute_post_is_signed_the_same_way(runner, monkeypatch) -> None:
    capture = _invoke(runner, monkeypatch, [])
    execute = next(c for c in capture if c["url"].endswith("/execute"))
    assert _verify(execute["headers"], execute["data"], "/api/v1/agent/coin-requests/execute")


def test_p4_a_signature_over_different_bytes_does_not_verify(runner, monkeypatch) -> None:
    capture = _invoke(runner, monkeypatch, [])
    register = next(c for c in capture if c["url"].endswith("/register"))
    tampered = register["data"] + b" "
    assert not _verify(register["headers"], tampered, "/api/v1/agent/coin-requests/register")
