"""#4498: PollLogDedup rate-limits repeated identical per-poll failure logs.

Done-when contract:
- first occurrence of a repeated failure emits immediately
- identical repeats are suppressed within the window, then re-emitted with
  the suppressed count
- different messages are different keys — new information never waits
- the monitor loops own one instance across poll cycles (wiring pins)
"""

from __future__ import annotations

import inspect

import pytest

from wallet_app.bridge.bridge_withdraw_shared import PollLogDedup


@pytest.fixture()
def emitted() -> list[tuple[str, str]]:
    records: list[tuple[str, str]] = []
    return records


class _CaptureLog:
    def __init__(self, sink: list[tuple[str, str]]) -> None:
        self._sink = sink

    def warning(self, msg: str, *args: object) -> None:
        self._sink.append(("warning", msg % args if args else msg))

    def error(self, msg: str, *args: object) -> None:
        self._sink.append(("error", msg % args if args else msg))


def test_first_occurrence_emits_immediately(emitted: list[tuple[str, str]]) -> None:
    d = PollLogDedup(_CaptureLog(emitted), interval_seconds=900.0)
    d.warning("chain head fetch failed: %s", "boom")
    assert emitted == [("warning", "chain head fetch failed: boom")]


def test_repeats_suppressed_then_reemitted_with_count(emitted: list[tuple[str, str]]) -> None:
    d = PollLogDedup(_CaptureLog(emitted), interval_seconds=900.0)
    d.warning("scan failed: %s", "boom")
    d.warning("scan failed: %s", "boom")
    d.warning("scan failed: %s", "boom")
    assert len(emitted) == 1, "repeats within the window must be suppressed"

    # window passes — next occurrence re-emits with the suppressed count
    template = "scan failed: %s"
    d._state[template] = (d._state[template][0] - 901.0, d._state[template][1])
    d.warning("scan failed: %s", "boom")
    assert len(emitted) == 2
    assert "(+2 identical repeats suppressed)" in emitted[1][1]


def test_distinct_messages_never_wait(emitted: list[tuple[str, str]]) -> None:
    d = PollLogDedup(_CaptureLog(emitted), interval_seconds=900.0)
    d.error("Sell lock scan failed — skipping poll: %s", "timeout")
    d.error("Escrow lock scan failed this poll: %s", "timeout")
    assert len(emitted) == 2, "different templates are different keys"


def test_recovery_after_failure_burst_logs_fresh(emitted: list[tuple[str, str]]) -> None:
    """After the window elapses (e.g. an outage that healed and recurred),
    a new failure burst logs again — dedup never permanently mutes a key."""
    d = PollLogDedup(_CaptureLog(emitted), interval_seconds=900.0)
    d.warning("chain head fetch failed: %s", "boom")
    template = "chain head fetch failed: %s"
    d._state[template] = (d._state[template][0] - 901.0, 0)
    d.warning("chain head fetch failed: %s", "boom")
    assert len(emitted) == 2
    assert "suppressed" not in emitted[1][1], "zero suppressed repeats — no suffix noise"


# --- wiring pins: the loops must own one instance across poll cycles ---


def test_exchange_loop_threads_dedup_into_poll() -> None:
    from wallet_app.bridge import exchange_settlement_monitor as esm

    sig = inspect.signature(esm.poll_exchange_settlements_once)
    assert "dedup" in sig.parameters, "poll entry must accept the loop-owned dedup instance"


def test_sell_loop_threads_dedup_into_poll() -> None:
    from wallet_app.bridge import sell_escrow_monitor as sem

    sig = inspect.signature(sem.poll_sells_once)
    assert "dedup" in sig.parameters


def test_withdraw_poll_threads_dedup() -> None:
    from wallet_app.bridge import bridge_withdraw_monitor as bwm

    sig = inspect.signature(bwm.poll_withdrawals_once)
    assert "dedup" in sig.parameters


def test_run_lane_uses_dedup_not_raw_logger() -> None:
    from wallet_app.bridge import exchange_settlement_monitor as esm

    src = inspect.getsource(esm._run_lane)
    assert "dedup.warning" in src and "dedup.error" in src
    assert "logger.warning" not in src and "logger.error" not in src
