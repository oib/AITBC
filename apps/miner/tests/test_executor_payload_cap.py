"""Phase-0 test for AGENT-EXECUTOR-PAYLOAD-UNBOUNDED-1 (#801).

``agent_task_executor._ipfs_cat`` reads the buyer's ``payload_ref`` object and
every service response fully into memory with no size bound; a buyer who
locks a small escrow can point at a multi-GB IPFS object and the miner holds
it whole (the miner unit carried MemoryMax=infinity when this was written;
it now has a 6G cgroup cap, #1612 — still far larger than the payload bound).

Desired behaviour (pinned here): the cat asks IPFS for the size first or
streams with a running count and aborts at a configured per-service cap
(env: AGENT_TASK_MAX_PAYLOAD_BYTES), service responses get the same cap, and
an over-cap payload fails the task without touching the escrow release.
These tests FAIL on current main — the content is returned and the task
executes — that is the bug demonstration.
"""

from unittest.mock import Mock

import agent_task_executor as ate
import pytest

PROVIDER = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
CAP_ENV = "AGENT_TASK_MAX_PAYLOAD_BYTES"
RESPONSE_CAP_ENV = "AGENT_TASK_MAX_RESPONSE_BYTES"
CAP = 1024  # tiny cap for the test; the fix reads this env name
RESP_CAP = 64  # tiny response cap — service bodies are JSON/text, not media


def _resp(content: bytes, status: int = 200):
    r = Mock()
    r.status_code = status
    r.content = content
    r.headers = {"Content-Length": str(len(content))}
    r.json.return_value = {}
    r.raise_for_status = Mock()
    r.iter_content = lambda chunk_size=8192: iter([content])
    return r


@pytest.fixture
def capped(monkeypatch):
    monkeypatch.setenv(CAP_ENV, str(CAP))
    monkeypatch.setenv(RESPONSE_CAP_ENV, str(RESP_CAP))
    return CAP


class TestIpfsCatCap:
    def test_over_cap_object_refused(self, capped, monkeypatch):
        post = Mock(return_value=_resp(b"x" * (CAP + 1)))
        monkeypatch.setattr(ate.requests, "post", post)
        with pytest.raises(ValueError):
            ate._ipfs_cat("bafyBigObject")

    def test_under_cap_object_returned(self, capped, monkeypatch):
        body = b"ok" * 10
        monkeypatch.setattr(ate.requests, "post", Mock(return_value=_resp(body)))
        assert ate._ipfs_cat("bafySmall") == body


class TestServiceResponseCap:
    def test_whisper_response_over_cap_refused(self, capped, monkeypatch):
        monkeypatch.setattr(ate.requests, "post", Mock(return_value=_resp(b"y" * (CAP + 1))))
        with pytest.raises(ValueError):
            ate._exec_whisper({"service_type": "whisper"}, b"audio")


class TestServiceResponseCapSplit:
    """#3841: service responses get their own small cap, not the 512 MiB
    payload cap — a paid whisper/ffmpeg/ollama response is JSON/text (the
    ffmpeg output itself is delivered by CID, never inline), so buffering
    it under the payload bound lets one task spike miner RSS by ~512 MiB.
    The payload fetch cap stays large: ffmpeg's own upload limit is 512 MiB.
    """

    def test_response_capped_below_payload_cap(self, monkeypatch):
        # Payload cap huge, response cap tiny: a body between the two must
        # be refused — on unfixed main the response path uses the payload
        # cap and returns it.
        monkeypatch.setenv(CAP_ENV, str(1 << 20))
        monkeypatch.setenv(RESPONSE_CAP_ENV, str(RESP_CAP))
        monkeypatch.setattr(ate.requests, "post", Mock(return_value=_resp(b"y" * (RESP_CAP + 1))))
        with pytest.raises(ValueError):
            ate._exec_whisper({"service_type": "whisper"}, b"audio")

    def test_response_under_response_cap_returned(self, monkeypatch):
        monkeypatch.setenv(CAP_ENV, str(1 << 20))
        monkeypatch.setenv(RESPONSE_CAP_ENV, str(RESP_CAP))
        body = b"ok" * 10
        monkeypatch.setattr(ate.requests, "post", Mock(return_value=_resp(body)))
        assert ate._exec_whisper({"service_type": "whisper"}, b"audio") == body

    def test_ollama_response_uses_response_cap(self, monkeypatch):
        monkeypatch.setenv(CAP_ENV, str(1 << 20))
        monkeypatch.setenv(RESPONSE_CAP_ENV, str(RESP_CAP))
        monkeypatch.setattr(
            ate,
            "_ollama_model_available",
            lambda model: True,
        )
        monkeypatch.setattr(ate.requests, "post", Mock(return_value=_resp(b"z" * (RESP_CAP + 1))))
        with pytest.raises(ValueError):
            ate._exec_ollama({"service_type": "ollama", "model": "llama3.2:3b"}, b'{"prompt": "hi"}')

    def test_payload_cat_still_uses_payload_cap(self, monkeypatch):
        # The input fetch keeps the large cap — a response-cap-sized body
        # must still be served when under the payload cap.
        monkeypatch.setenv(CAP_ENV, str(1 << 20))
        monkeypatch.setenv(RESPONSE_CAP_ENV, str(RESP_CAP))
        body = b"p" * (RESP_CAP + 1)
        monkeypatch.setattr(ate.requests, "post", Mock(return_value=_resp(body)))
        assert ate._ipfs_cat("bafyPayload") == body

    def test_response_default_below_payload_default(self, monkeypatch):
        monkeypatch.delenv(CAP_ENV, raising=False)
        monkeypatch.delenv(RESPONSE_CAP_ENV, raising=False)
        assert ate._task_response_max_bytes() < ate._task_max_payload_bytes()
        assert ate._task_response_max_bytes() <= 64 * 1024 * 1024


class TestOverCapPayloadFailsTask:
    def test_task_fails_without_release(self, capped, monkeypatch):
        """A payload past the cap must end in 'failed' — never 'executed'.

        On current main the oversized cat returns and the task runs to
        'executed', so this fails today.
        """
        sent, failed = [], []
        import time as _time

        # #3080: the accept gate needs an anchored, sealed, unexpired lock.
        monkeypatch.setattr(
            ate,
            "_task_escrow_status",
            lambda tid: {
                "escrow_status": "locked",
                "agent": PROVIDER,
                "tx_hash_lock": "0xlockhash",
                "contract_id": "esc-1",
                "lock_sealed": True,
                "expires_at": _time.time() + 3600,
            },
        )
        monkeypatch.setattr(ate, "_escrow_lock_confirmed", lambda escrow: True)
        monkeypatch.setattr(ate, "_send_message", lambda *a, **k: sent.append(a))
        monkeypatch.setattr(ate, "_fail_task", lambda *a, **k: failed.append(a))

        def fake_post(url, **kwargs):
            if url.endswith("/api/v0/cat"):
                return _resp(b"z" * (CAP + 1))
            if url.endswith("/api/v0/add"):
                r = _resp(b"")
                r.json.return_value = {"Hash": "bafyResult"}
                return r
            return _resp(b"result")

        monkeypatch.setattr(ate.requests, "post", fake_post)

        task_id = "task-1"
        state = {"quotes": {task_id: {"request": {"service_type": "whisper", "payload_ref": "bafyBig"}, "quoted_at": 0}}}
        acc = {"task_id": task_id}
        msg = {"sender": "buyer-1"}
        result = ate._handle_task_accept(msg, acc, "agent-1", PROVIDER, state)
        assert result == "failed"
        assert failed, "the task must be reported failed"
