"""#3688 pins: an in-flight <500 response must not unlatch an open breaker.

Sequence: breaker opens at the failure threshold; a request admitted before
the open lands its <500 response afterwards. Pre-fix, the non-probe
``status_code < 500`` branch reset ``failures`` and ``last_failure_time`` —
and ``check_circuit_breaker`` requires ``last_failure_time is not None``
for the half-open timeout, so the breaker stayed open FOREVER (no probe
ever admitted).
"""

import api_gateway.main as gateway


def _svc(name="test-svc-inflight"):
    gateway.circuit_breaker_state[name] = {
        "failures": 0,
        "last_failure_time": None,
        "is_open": False,
        "probe_in_flight": False,
    }
    return name


def test_inflight_success_does_not_latch_open_breaker():
    name = _svc()
    for _ in range(gateway.CIRCUIT_BREAKER_THRESHOLD):
        gateway.record_failure(name)
    assert gateway.circuit_breaker_state[name]["is_open"] is True
    last_failure = gateway.circuit_breaker_state[name]["last_failure_time"]
    assert last_failure is not None

    # The pre-open in-flight request completes successfully while open.
    gateway.note_upstream_response(name, 200)

    state = gateway.circuit_breaker_state[name]
    assert state["is_open"] is True
    assert state["last_failure_time"] == last_failure, "open breaker's clock must survive"

    # After the timeout a half-open probe is admitted again.
    state["last_failure_time"] = 0  # far in the past
    assert gateway.check_circuit_breaker(name) is True
    assert state["probe_in_flight"] is True


def test_inflight_success_still_closes_via_probe():
    """The half-open probe path is unchanged: probe <500 closes the breaker."""
    name = _svc()
    for _ in range(gateway.CIRCUIT_BREAKER_THRESHOLD):
        gateway.record_failure(name)
    state = gateway.circuit_breaker_state[name]
    state["last_failure_time"] = 0
    assert gateway.check_circuit_breaker(name) is True  # admits the probe

    gateway.note_upstream_response(name, 200)
    assert state["is_open"] is False
    assert state["failures"] == 0
    assert state["last_failure_time"] is None


def test_closed_breaker_still_forgives_failures():
    """#1428 semantics preserved: <500 on a healthy service resets the count."""
    name = _svc()
    for _ in range(gateway.CIRCUIT_BREAKER_THRESHOLD - 1):
        gateway.record_failure(name)
    gateway.note_upstream_response(name, 200)
    assert gateway.circuit_breaker_state[name]["failures"] == 0
    assert gateway.circuit_breaker_state[name]["last_failure_time"] is None
