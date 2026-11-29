"""#3683 pins: a poison inbox message must not be retried forever.

Pre-fix, any handler exception was caught, logged and returned *without*
marking the message read — a deterministic failure (e.g. a ``task_accept``
carrying a list ``task_id``, which raises ``TypeError: unhashable type`` in
``state["quotes"].get(task_id)``) was re-handled with an ERROR line on every
30 s sweep for the whole 7-day message TTL, and ~100 such messages fill the
executor's only inbox page so real work starves.

Post-fix: task-scoped envelopes without a non-empty-string ``task_id`` are
dropped as read up front; permanent error classes drop on first failure;
transient classes retry but are dropped after ``_INBOX_MAX_FAILURES``.
"""

import json

import agent_task_executor as ate
import pytest
import requests

PROVIDER = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
BUYER = "buyer-node0"


@pytest.fixture()
def executor(tmp_path, monkeypatch):
    """Isolated executor state + captured mark-read traffic."""
    monkeypatch.setattr(ate, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(ate, "COORDINATOR_URL", "http://coord.local")
    monkeypatch.setattr(ate, "AGENT_EXECUTOR_ID", "aitbc-miner-1")
    monkeypatch.setattr(ate, "_register_agent", lambda *a, **k: True)
    monkeypatch.setattr(ate, "_send_message", lambda *a, **k: True)
    read = []
    monkeypatch.setattr(ate, "_mark_read", read.append)
    return {"read": read}


def _msg(msg_id, message_type, content, sender=BUYER):
    return {
        "message_id": msg_id,
        "message_type": message_type,
        "sender": sender,
        "recipient": "aitbc-miner-1",
        "content": json.dumps(content),
    }


def _inbox(monkeypatch, messages):
    monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: messages)


def _state():
    return ate._load_state()


class TestPoisonInbox:
    def test_list_task_id_accept_is_dropped_and_marked_read(self, executor, monkeypatch):
        """The reported poison: task_id arrives as a list -> unhashable TypeError."""
        _inbox(monkeypatch, [_msg("m-poison", "task_accept", {"task_id": ["t-1", "t-2"]})])

        ate.sweep_once(PROVIDER, {})

        assert "m-poison" in executor["read"]
        assert "m-poison" in _state()["done"]

    def test_missing_task_id_request_is_dropped(self, executor, monkeypatch):
        _inbox(
            monkeypatch,
            [
                _msg(
                    "m-notid",
                    "task_request",
                    {
                        "service_type": "whisper",
                        "model": "base",
                        "payload_ref": "QmX",
                        "max_price": "0.05",
                    },
                )
            ],
        )

        ate.sweep_once(PROVIDER, {})

        assert "m-notid" in executor["read"]

    def test_permanent_handler_error_drops_on_first_failure(self, executor, monkeypatch):
        """A deterministic TypeError inside the handler is poison: drop now."""
        monkeypatch.setattr(
            ate,
            "_handle_task_accept",
            lambda *a, **k: (_ for _ in ()).throw(TypeError("unhashable type: 'list'")),
        )
        _inbox(monkeypatch, [_msg("m-type", "task_accept", {"task_id": "t-1"})])

        ate.sweep_once(PROVIDER, {})

        assert "m-type" in executor["read"]
        assert "m-type" in _state()["done"]

    def test_transient_error_retries_then_drops_at_cap(self, executor, monkeypatch):
        """RequestException stays retryable — but not forever."""
        monkeypatch.setattr(ate, "_INBOX_MAX_FAILURES", 3)
        monkeypatch.setattr(
            ate,
            "_handle_task_request",
            lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("coord down")),
        )
        _inbox(
            monkeypatch,
            [
                _msg(
                    "m-transient",
                    "task_request",
                    {"task_id": "t-1", "service_type": "whisper", "model": "base"},
                )
            ],
        )

        ate.sweep_once(PROVIDER, {})
        assert "m-transient" not in executor["read"]  # attempt 1: retry
        assert _state()["inbox_fails"]["m-transient"] == 1

        ate.sweep_once(PROVIDER, {})
        assert "m-transient" not in executor["read"]  # attempt 2: retry

        ate.sweep_once(PROVIDER, {})
        assert "m-transient" in executor["read"]  # attempt 3 == cap: drop
        assert "m-transient" in _state()["done"]

    def test_transient_recovers_before_cap(self, executor, monkeypatch):
        """A transient failure that clears is handled normally and read."""
        calls = {"n": 0}

        def flaky(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise requests.Timeout("slow coord")
            return "quoted"

        monkeypatch.setattr(ate, "_handle_task_request", flaky)
        _inbox(
            monkeypatch,
            [
                _msg(
                    "m-recovers",
                    "task_request",
                    {
                        "task_id": "t-1",
                        "service_type": "whisper",
                        "model": "base",
                        "payload_ref": "QmX",
                        "max_price": "0.05",
                    },
                )
            ],
        )

        ate.sweep_once(PROVIDER, {})
        assert "m-recovers" not in executor["read"]

        ate.sweep_once(PROVIDER, {})
        assert "m-recovers" in executor["read"]
        assert calls["n"] == 2

    def test_failure_ledger_is_bounded_and_pruned(self, executor, monkeypatch):
        """Read/dropped messages leave no residue in inbox_fails."""
        monkeypatch.setattr(ate, "_INBOX_MAX_FAILURES", 1)
        monkeypatch.setattr(
            ate,
            "_handle_task_request",
            lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("down")),
        )
        _inbox(
            monkeypatch,
            [
                _msg(
                    "m-once",
                    "task_request",
                    {"task_id": "t-1", "service_type": "whisper", "model": "base"},
                )
            ],
        )

        ate.sweep_once(PROVIDER, {})  # fails once -> dropped at cap 1
        assert "m-once" in executor["read"]

        fails = _state().get("inbox_fails", {})
        assert "m-once" not in fails  # pruned with the done set
