"""#3261 pins: agent message sign/verify round trip.

send_message signs RSA-PSS (AgentIdentity.sign_message); receive_message
must verify the same scheme against the sender's PEM fetched from the
agent-coordinator registry route — not Ed25519, not coordinator-api.
"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aitbc_agent.agent import Agent  # noqa: E402


def _agent(name: str) -> Agent:
    return Agent.create(name=name, agent_type="worker", capabilities={"compute_type": "inference"})


def _signed_content() -> tuple[Agent, dict]:
    """Run send_message against a mock transport; return (sender, content)."""
    sender = _agent("sender")
    captured = {}

    async def _post(endpoint, json=None, **kwargs):
        captured["endpoint"] = endpoint
        captured["body"] = json
        return {"status": "success"}

    sender.http_client.post = AsyncMock(side_effect=_post)

    async def _send():
        assert await sender.send_message("recipient-1", "ping", {"n": 1}) is True

    asyncio.run(_send())
    assert captured["endpoint"] == "/api/v1/agent/messages/send"
    return sender, captured["body"]["content"]


def _receiver_for(sender: Agent) -> Agent:
    receiver = _agent("receiver")

    async def _get(endpoint, **kwargs):
        assert endpoint == f"/v1/agents/{sender.identity.id}"
        return {
            "status": "success",
            "agent": {"agent_id": sender.identity.id, "metadata": {"public_key": sender.identity.public_key}},
        }

    receiver.http_client.get = AsyncMock(side_effect=_get)
    return receiver


class TestSignVerifyRoundTrip:
    def test_send_then_receive_verifies(self):
        sender, content = _signed_content()
        receiver = _receiver_for(sender)
        assert asyncio.run(receiver.receive_message(dict(content))) is True

    def test_tampered_signature_rejected(self):
        sender, content = _signed_content()
        receiver = _receiver_for(sender)
        tampered = dict(content)
        sig = tampered["signature"]
        tampered["signature"] = ("0" if sig[0] != "0" else "1") + sig[1:]
        assert asyncio.run(receiver.receive_message(tampered)) is False

    def test_tampered_payload_rejected(self):
        sender, content = _signed_content()
        receiver = _receiver_for(sender)
        tampered = dict(content)
        tampered["payload"] = {"n": 2}
        assert asyncio.run(receiver.receive_message(tampered)) is False

    def test_missing_signature_rejected(self):
        receiver = _agent("receiver")
        receiver.http_client.get = AsyncMock()
        assert asyncio.run(receiver.receive_message({"from": "x", "type": "t"})) is False
        receiver.http_client.get.assert_not_awaited()

    def test_unknown_sender_rejected(self):
        sender, content = _signed_content()
        receiver = _agent("receiver")
        receiver.http_client.get = AsyncMock(return_value={"status": "error", "detail": "not found"})
        assert asyncio.run(receiver.receive_message(dict(content))) is False

    def test_key_fetch_uses_coordinator_agents_route(self):
        """The lookup must hit /v1/agents/{id} on http_client — the old code
        dialled coordinator-api :8203 /v1/agent-identity/{id} (404)."""
        sender, content = _signed_content()
        receiver = _receiver_for(sender)
        asyncio.run(receiver.receive_message(dict(content)))
        endpoint = receiver.http_client.get.await_args[0][0]
        assert endpoint == f"/v1/agents/{sender.identity.id}"
        assert "agent-identity" not in endpoint
