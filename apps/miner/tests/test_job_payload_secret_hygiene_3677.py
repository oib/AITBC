"""Pins for #3677: job payloads and shop credentials must not leak.

Three legs from the row's next_action:
- production_miner / miner_job_execution log job id + type only, never the
  payload (which can carry the buyer's access_key/access_secret);
- the agent executor persists quotes with access_key/access_secret stripped
  (the live request stays in memory for execution);
- the executor state file is written 0600.
"""

import json
import logging
import os
import stat
import time
from unittest.mock import Mock

import agent_task_executor as ate
import miner_job_execution as mje
import production_miner as pm
import pytest

PROVIDER = "0x4A5b3bf95aa06072c568Cfcb7392B4e86608B5D2"
BUYER = "buyer-node0"
SECRET_KEY = "AKIA-SECRET-ACCESS-KEY-123"
SECRET_SECRET = "shop-secret-value-456"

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
def _clean(monkeypatch):
    for var in ("AGENT_SIGNING_KEY", "AGENT_EXECUTOR_SIGNING_KEY", "MINER_WALLET_ADDRESS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MINER_WALLET_KEY_FILE", "/nonexistent/test-wallet.json")
    live = getattr(ate, "_LIVE_REQUESTS", None)
    if live is not None:
        live.clear()
    yield
    if live is not None:
        live.clear()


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
        "access_key": SECRET_KEY,
        "access_secret": SECRET_SECRET,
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


class TestJobPayloadLogHygiene:
    def test_execute_job_logs_id_and_type_not_payload(self, monkeypatch, caplog):
        """miner_job_execution must not dump the payload — it carries shop creds."""
        monkeypatch.setattr(mje, "_submit_failure", lambda *a, **k: None)
        job = {
            "job_id": "j-secret",
            "payload": {
                "type": "definitely-unsupported",
                "access_key": SECRET_KEY,
                "access_secret": SECRET_SECRET,
                "prompt": "hello",
            },
        }
        with caplog.at_level(logging.INFO, logger=mje.logger.name):
            mje.execute_job(job, [])
        text = caplog.text
        assert "j-secret" in text
        assert "definitely-unsupported" in text
        assert SECRET_KEY not in text
        assert SECRET_SECRET not in text
        assert "hello" not in text

    def test_poll_logs_id_and_type_not_payload(self, monkeypatch, caplog):
        """production_miner.poll_for_jobs must not dump the received job."""
        monkeypatch.setattr(pm, "COORDINATOR_URL", "http://coord.local")
        monkeypatch.setattr(pm, "AUTH_TOKEN", "tok")
        monkeypatch.setattr(pm, "MINER_ID", "miner-1")
        job = {
            "job_id": "j-poll",
            "payload": {"type": "inference", "access_key": SECRET_KEY, "access_secret": SECRET_SECRET},
        }
        monkeypatch.setattr(pm.requests, "post", lambda *a, **k: _resp(json_data=job))
        with caplog.at_level(logging.INFO, logger=pm.logger.name):
            result = pm.poll_for_jobs()
        assert result == job
        text = caplog.text
        assert "j-poll" in text
        assert "inference" in text
        assert SECRET_KEY not in text
        assert SECRET_SECRET not in text


class TestExecutorSecretHygiene:
    def test_quote_persists_redacted_but_keeps_live_request(self, executor, monkeypatch):
        """The state file carries no shop credentials; _LIVE_REQUESTS does."""
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_request", _task_request())])
        monkeypatch.setattr(ate, "_service_ready", lambda s: True)
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow())
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["quoted"] == 1

        raw = ate.STATE_PATH.read_text()
        assert SECRET_KEY not in raw
        assert SECRET_SECRET not in raw
        persisted = json.loads(raw)
        persisted_req = persisted["quotes"]["t-1"]["request"]
        assert "access_key" not in persisted_req
        assert "access_secret" not in persisted_req
        # The live in-memory request still carries the credentials.
        assert ate._LIVE_REQUESTS["t-1"]["access_key"] == SECRET_KEY
        assert ate._LIVE_REQUESTS["t-1"]["access_secret"] == SECRET_SECRET
        # And a fresh load sees the redacted copy.
        loaded_req = ate._load_state()["quotes"]["t-1"]["request"]
        assert "access_key" not in loaded_req

    def test_state_file_is_0600(self, executor):
        ate._save_state({"done": [], "quotes": {}})
        mode = stat.S_IMODE(os.stat(ate.STATE_PATH).st_mode)
        assert mode == 0o600

    def test_legacy_state_file_secrets_scrubbed_on_load(self, executor):
        """A state file written before the fix is redacted when loaded."""
        legacy = {
            "done": [],
            "quotes": {
                "t-old": {
                    "buyer": BUYER,
                    "request": {"task_id": "t-old", "access_key": SECRET_KEY, "access_secret": SECRET_SECRET},
                }
            },
        }
        ate.STATE_PATH.write_text(json.dumps(legacy))
        loaded = ate._load_state()
        req = loaded["quotes"]["t-old"]["request"]
        assert "access_key" not in req
        assert "access_secret" not in req
        assert req["task_id"] == "t-old"

    def test_execution_uses_live_request_with_credentials(self, executor, monkeypatch):
        """End-to-end: after the persisted copy is redacted, execution still
        forwards the credentials from the live request to the shop handler."""
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_request", _task_request())])
        monkeypatch.setattr(ate, "_service_ready", lambda s: True)
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow())
        ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert ate._LIVE_REQUESTS["t-1"]["access_key"] == SECRET_KEY

        seen = {}

        def capture_handler(req, payload):
            seen.update(req)
            return b'{"text":"ok"}'

        monkeypatch.setitem(ate.SERVICE_HANDLERS, "whisper", capture_handler)
        monkeypatch.setattr(
            ate,
            "_fetch_inbox",
            lambda *a, **k: [_msg("m2", "task_accept", {"task_id": "t-1"}, sender=BUYER)],
        )
        monkeypatch.setattr(ate, "_fetch_task_payload", lambda tid, cid: b"audio")
        monkeypatch.setattr(ate, "_ipfs_add", lambda data, filename="r": "bafyResult")
        monkeypatch.setattr(
            ate,
            "_complete_task",
            lambda t, w, amount_units=None, result_ref=None, job_tx_hash=None, result_hash=None: {"tx_hash_release": "0xrel"},
        )
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["executed"] == 1
        assert seen.get("access_key") == SECRET_KEY
        assert seen.get("access_secret") == SECRET_SECRET
