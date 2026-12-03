"""#3965 pins — the miner executor reports the echoed island at registration.

The coordinator echoes island_id in the nonce response; the executor puts
it into the registration body so the directory row carries the island the
agent runs on. Without the echo the body simply omits the key (the server
fallback then applies) — registration must never break over this.
"""

from __future__ import annotations

import agent_task_executor as ate

PROVIDER = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"


def _resp(json_data=None, status=200):
    class R:
        def __init__(self):
            self.status_code = status
            self._json = json_data or {}
            self.text = ""

        def json(self):
            return self._json

    return R()


def _new_keypair():
    from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

    pk = generate_ethereum_private_key()
    return pk, derive_ethereum_address(pk)


def _install(monkeypatch, nonce_payload, captured):
    def fake_get(url, **kwargs):
        if url.endswith("/v1/agents/nonce"):
            return _resp(nonce_payload)
        return _resp({"agent": {}})

    def fake_post(url, **kwargs):
        captured["json"] = kwargs.get("json")
        return _resp({"status": "success"})

    monkeypatch.setattr(ate.requests, "get", fake_get)
    monkeypatch.setattr(ate.requests, "post", fake_post)


def test_registration_body_carries_the_echoed_island(monkeypatch) -> None:
    pk, addr = _new_keypair()
    monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
    captured = {}
    _install(monkeypatch, {"nonce": "n-1", "chain_id": "bc-2", "island_id": "bc-2-island"}, captured)
    assert ate._register_agent("aitbc-miner-1", addr, ["whisper"])
    assert captured["json"]["island_id"] == "bc-2-island"


def test_registration_omits_island_when_the_echo_lacks_it(monkeypatch) -> None:
    pk, addr = _new_keypair()
    monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
    captured = {}
    _install(monkeypatch, {"nonce": "n-1", "chain_id": "bc-2"}, captured)
    assert ate._register_agent("aitbc-miner-1", addr, ["whisper"])
    assert "island_id" not in captured["json"]
