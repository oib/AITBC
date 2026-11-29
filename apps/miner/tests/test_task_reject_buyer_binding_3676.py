"""Pins for #3676: task_reject must be bound to the quoting buyer.

Before the fix, ``_process_inbox_message`` popped ``state["quotes"][task_id]``
on a ``task_reject`` from ANY sender. A third party who reads ``task_id`` off
the public escrow lock could reject our quote — the buyer's paid
``task_accept`` was then ignored (escrow locked until expiry) or a finished
task's release quote was dropped. ``task_accept``/``task_attest`` already
check ``quote["buyer"]``; ``task_reject`` now does the same.
"""

import json
import time
from unittest.mock import Mock

import agent_task_executor as ate
import pytest

PROVIDER = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
BUYER = "buyer-node0"
STRANGER = "mallory-node9"

PRICE_TABLE = {
    "whisper": {"service_type": "whisper", "model": "base", "price": "0.02"},
}


def _resp(json_data=None, status=200, content=b"", text=None):
    r = Mock()
    r.status_code = status
    r.json.return_value = json_data if json_data is not None else {}
    r.content = content
    r.text = text if text is not None else ""
    r.iter_content = lambda n=8192, *a, **k: iter([content] if content else [b""])
    r.close = Mock()
    r.raise_for_status = Mock()
    if status >= 400:
        import requests

        r.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}")
    return r


def _msg(msg_id: str, message_type: str, content: dict, sender: str = BUYER) -> dict:
    return {
        "message_id": msg_id,
        "message_type": message_type,
        "sender": sender,
        "recipient": "aitbc-miner-1",
        "content": json.dumps(content),
    }


@pytest.fixture(autouse=True)
def _clean_signing_env(monkeypatch):
    for var in ("AGENT_SIGNING_KEY", "AGENT_EXECUTOR_SIGNING_KEY", "MINER_WALLET_ADDRESS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MINER_WALLET_KEY_FILE", "/nonexistent/test-wallet.json")


@pytest.fixture()
def executor(tmp_path, monkeypatch):
    monkeypatch.setattr(ate, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(ate, "COORDINATOR_URL", "http://coord.local")
    monkeypatch.setattr(ate, "AGENT_EXECUTOR_ID", "aitbc-miner-1")
    sent = []

    def fake_send(sender, recipient, message_type, content):
        sent.append((message_type, content, recipient))
        return True

    monkeypatch.setattr(ate, "_send_message", fake_send)
    monkeypatch.setattr(ate, "_mark_read", lambda mid: None)
    monkeypatch.setattr(ate, "_register_agent", lambda *a, **k: True)
    return {"sent": sent}


def _task_request(task_id="t-1", **over):
    req = {
        "task_id": task_id,
        "service_type": "whisper",
        "model": "base",
        "payload_ref": "QmPayload",
        "max_price": "0.05",
        "escrow_id": "esc-1",
    }
    req.update(over)
    return req


def _locked_escrow(task_id="t-1", agent=PROVIDER, amount=72_000_000):
    return {
        "task_id": task_id,
        "escrow_status": "locked",
        "agent": agent,
        "amount": amount,
        "tx_hash_lock": "0xlockhash",
        "contract_id": "esc-1",
        "lock_sealed": True,
        "expires_at": time.time() + 3600,
    }


def _seed_quote(task_id="t-1", buyer=BUYER):
    state = ate._load_state()
    quote = {
        "price": "0.02",
        "offer_id": "whisper-base",
        "offer_model": "base",
        "request": _task_request(task_id),
        "quoted_at": time.time(),
    }
    if buyer is not None:
        quote["buyer"] = buyer
    state["quotes"][task_id] = quote
    ate._save_state(state)


def _quote_present(task_id="t-1") -> bool:
    return task_id in ate._load_state()["quotes"]


class TestTaskRejectBuyerBinding:
    def test_buyer_reject_drops_quote(self, executor, monkeypatch):
        _seed_quote()
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_reject", {"task_id": "t-1"}, sender=BUYER)])
        ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert not _quote_present()

    def test_stranger_reject_keeps_quote(self, executor, monkeypatch):
        """The audit repro: a third party's task_reject must not drop the quote."""
        _seed_quote()
        monkeypatch.setattr(
            ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_reject", {"task_id": "t-1"}, sender=STRANGER)]
        )
        ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert _quote_present()

    def test_stranger_reject_then_buyer_accept_executes(self, executor, monkeypatch):
        """End-to-end: after a stranger's reject the buyer's paid accept still runs."""
        _seed_quote()
        monkeypatch.setattr(
            ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_reject", {"task_id": "t-1"}, sender=STRANGER)]
        )
        ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert _quote_present()

        monkeypatch.setattr(
            ate,
            "_fetch_inbox",
            lambda *a, **k: [_msg("m2", "task_accept", {"task_id": "t-1"}, sender=BUYER)],
        )
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow())
        monkeypatch.setattr(ate, "_ipfs_cat", lambda cid, **k: b"audio-bytes")
        monkeypatch.setattr(ate, "_ipfs_add", lambda data, filename="r": "bafyResult")
        monkeypatch.setitem(ate.SERVICE_HANDLERS, "whisper", lambda req, payload: b'{"text":"hello"}')

        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["executed"] == 1
        types = [s[0] for s in executor["sent"]]
        assert "task_result" in types

    def test_reject_for_unknown_task_is_noop(self, executor, monkeypatch):
        monkeypatch.setattr(
            ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_reject", {"task_id": "nope"}, sender=STRANGER)]
        )
        ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert executor["sent"] == []

    def test_quote_without_buyer_stays_rejectable(self, executor, monkeypatch):
        """Legacy quotes predating the buyer field keep the old any-sender semantics,
        matching task_accept/task_attest's empty-quoted_buyer passthrough."""
        _seed_quote(buyer=None)
        monkeypatch.setattr(
            ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_reject", {"task_id": "t-1"}, sender=STRANGER)]
        )
        ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert not _quote_present()
