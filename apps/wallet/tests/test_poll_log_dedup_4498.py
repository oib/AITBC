"""#4498: PollLogDedup rate-limits repeated identical per-poll failure logs.

Done-when contract:
- first occurrence of a repeated failure emits immediately
- identical repeats (same level AND same rendered text) are suppressed
  within the window, then re-emitted with the suppressed count
- same template but different rendered content (lane label, error text)
  is a different failure — never suppressed (validator respin pin)
- same rendered text at a different level is never cross-suppressed
  (a transient warning must not hide a subsequent real-failure error)
- the monitor loops own one instance across poll cycles (wiring pins)
"""

from __future__ import annotations

import inspect
import time

import pytest

from wallet_app.bridge.bridge_withdraw_shared import PollLogDedup


class _CaptureLog:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def _render(self, msg: str, args: tuple[object, ...]) -> str:
        # logging itself never raises on bad formats — neither does this capture
        try:
            return msg % args if args else msg
        except Exception:  # noqa: BLE001
            return f"{msg} (unformattable args: {args!r})"

    def warning(self, msg: str, *args: object) -> None:
        self.records.append(("warning", self._render(msg, args)))

    def error(self, msg: str, *args: object) -> None:
        self.records.append(("error", self._render(msg, args)))


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [10_000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    return now


def test_first_occurrence_emits_immediately(clock: list[float]) -> None:
    log = _CaptureLog()
    d = PollLogDedup(log, interval_seconds=900.0)
    d.warning("chain head fetch failed: %s", "boom")
    assert log.records == [("warning", "chain head fetch failed: boom")]


def test_repeats_suppressed_then_reemitted_with_count(clock: list[float]) -> None:
    log = _CaptureLog()
    d = PollLogDedup(log, interval_seconds=900.0)
    d.warning("scan failed: %s", "boom")
    clock[0] += 30
    d.warning("scan failed: %s", "boom")
    clock[0] += 30
    d.warning("scan failed: %s", "boom")
    assert len(log.records) == 1, "repeats within the window must be suppressed"

    clock[0] += 901  # window passes
    d.warning("scan failed: %s", "boom")
    assert len(log.records) == 2
    assert "(+2 identical repeats suppressed)" in log.records[1][1]


def test_same_template_different_lane_not_suppressed(clock: list[float]) -> None:
    """Validator respin pin: _run_lane shares one template across all four
    lanes — a persistent lock-lane failure must never suppress a NEW
    backing-lane failure, which is genuinely new information."""
    log = _CaptureLog()
    d = PollLogDedup(log, interval_seconds=900.0)
    d.error("%s failed this poll: %s", "Escrow lock scan", "timeout")
    d.error("%s failed this poll: %s", "Escrow lock scan", "timeout")  # repeat — suppressed
    d.error("%s failed this poll: %s", "Backing scan", "timeout")  # different lane — must emit
    levels = [r[1] for r in log.records]
    assert len(levels) == 2, f"backing-lane failure was suppressed: {levels}"
    assert "Backing scan" in levels[1]


def test_same_template_different_error_not_suppressed(clock: list[float]) -> None:
    """Same lane, but the failure mode changes — new information, must emit."""
    log = _CaptureLog()
    d = PollLogDedup(log, interval_seconds=900.0)
    d.warning("Sell lock scan failed — skipping poll: %s", "connection refused")
    d.warning("Sell lock scan failed — skipping poll: %s", "corrupt settlement row")
    assert len(log.records) == 2


def test_level_escalation_never_cross_suppressed(clock: list[float]) -> None:
    """Validator respin pin: in _run_lane the SAME template serves warning
    (transient) and error (real failure). A transient-warning burst must
    not suppress the severity escalation when the real bug appears."""
    log = _CaptureLog()
    d = PollLogDedup(log, interval_seconds=900.0)
    d.warning("%s failed this poll: %s", "Escrow lock scan", "connection refused")
    d.error("%s failed this poll: %s", "Escrow lock scan", "connection refused")
    assert len(log.records) == 2
    assert log.records[1][0] == "error"


def test_volatile_content_simply_never_dedups(clock: list[float]) -> None:
    """Content that renders differently every cycle (heights, timestamps)
    is not a repeated identical failure — conservative pass-through."""
    log = _CaptureLog()
    d = PollLogDedup(log, interval_seconds=900.0)
    for height in (100, 101, 102):
        d.warning("chain head fetch failed at height %s: timeout", height)
        clock[0] += 5
    assert len(log.records) == 3


def test_post_window_fresh_burst_has_no_suffix_noise(clock: list[float]) -> None:
    log = _CaptureLog()
    d = PollLogDedup(log, interval_seconds=900.0)
    d.warning("chain head fetch failed: %s", "boom")
    clock[0] += 901
    d.warning("chain head fetch failed: %s", "boom")
    assert len(log.records) == 2
    assert "suppressed" not in log.records[1][1]


def test_unformattable_message_emits_without_dedup(clock: list[float]) -> None:
    log = _CaptureLog()
    d = PollLogDedup(log, interval_seconds=900.0)
    d.warning("broken %s %s template", "only-one-arg")  # type: ignore[arg-type]
    assert len(log.records) == 1, "a rendering failure must never lose the emission"


def test_state_is_bounded_under_volatile_stream(clock: list[float]) -> None:
    log = _CaptureLog()
    d = PollLogDedup(log, interval_seconds=900.0)
    for i in range(PollLogDedup._STATE_CAP + 100):
        d.warning("volatile failure %s", i)
        clock[0] += 1
    assert len(d._state) <= PollLogDedup._STATE_CAP + 1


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
