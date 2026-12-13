"""#4624 pins — the executor advertises its served services as capabilities.

``agent-comm discover --capabilities whisper`` filters on the registry
record's ``capabilities`` list only. The executor registered just
``paid_delegation`` while the service names lived in ``services``, so
capability discovery found no provider even though the executor serves
whisper/ffmpeg/ollama/ipfs.
"""

from __future__ import annotations

import agent_task_executor as ate


def _resp(json_data=None, status=200):
    class R:
        def __init__(self):
            self.status_code = status
            self._json = json_data or {}
            self.text = ""

        def json(self):
            return self._json

    return R()


def _capture_registration(monkeypatch, services):
    captured = {}

    def fake_get(url, **kwargs):
        if url.endswith("/v1/agents/nonce"):
            return _resp({"nonce": "n-1", "chain_id": "bc-2"})
        return _resp({"agent": {}})

    def fake_post(url, **kwargs):
        captured["json"] = kwargs.get("json")
        return _resp({"status": "success"})

    monkeypatch.setattr(ate.requests, "get", fake_get)
    monkeypatch.setattr(ate.requests, "post", fake_post)
    # No signing key → the registration body is built without identity proof.
    monkeypatch.delenv("AGENT_SIGNING_KEY", raising=False)
    monkeypatch.setattr(ate, "_signing_material", lambda wallet: (None, None))
    assert ate._register_agent("aitbc-miner-1", "0xProvider", services)
    return captured["json"]


def test_capabilities_include_served_services(monkeypatch) -> None:
    body = _capture_registration(monkeypatch, ["whisper", "ffmpeg", "ollama", "ipfs"])
    assert body["capabilities"] == ["paid_delegation", "whisper", "ffmpeg", "ollama", "ipfs"]
    assert body["services"] == ["whisper", "ffmpeg", "ollama", "ipfs"]


def test_capabilities_dedup_and_empty_services(monkeypatch) -> None:
    body = _capture_registration(monkeypatch, ["whisper", "paid_delegation", "whisper"])
    assert body["capabilities"] == ["paid_delegation", "whisper"]

    body = _capture_registration(monkeypatch, [])
    assert body["capabilities"] == ["paid_delegation"]
