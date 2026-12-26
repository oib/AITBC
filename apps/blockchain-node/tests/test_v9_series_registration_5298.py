"""#5298 — event-only v9 refusal series must exist from process start.

The fleet alert sweep: prometheus has zero series for
``v9_would_reject_attest_not_at_parent_total`` fleet-wide, and the
dead-rule checker fails every cycle. Discrimination result (in the issue):
the increment wiring is real — the refusal reaches ``count_v9_would_reject``
when the event occurs — so the defect is registration, not wiring: an
event-only counter that never fires leaves no series at all.

The fix eager-zeroes every known per-reason attest series at import time,
the same principle v9_policy already states for the aggregate: an eager 0
is evidence, an absent series is not.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import aitbc_chain.consensus.remote_attestation_listener as listener
from aitbc_chain.metrics import metrics_registry


@pytest.fixture(autouse=True)
def _fresh_registry():
    """The pins assert process-start registry state — but the registry is
    process-global and shared with every other test in the suite: pollution
    increments break the at-zero pin, and the max-keys cap can crowd the v9
    series out entirely when the listener imports late in a full run (#5326).
    Resetting and re-registering reconstructs exactly the state the pins mean:
    registrations present, values zero."""
    metrics_registry.reset()
    listener.register_attest_v9_series()
    yield


SRC = Path(__file__).resolve().parent.parent / "src" / "aitbc_chain" / "consensus"


def test_p1_alert_named_series_exists_at_zero():
    """The exact series the dead-rule checker named must render — at zero —
    without the event ever firing."""
    text = metrics_registry.render_prometheus()
    assert "v9_would_reject_attest_not_at_parent_total 0.0" in text


def test_p2_every_registered_reason_series_renders():
    """All known refusal reasons render as series from process start."""
    text = metrics_registry.render_prometheus()
    missing = [reason for reason in listener.ATTEST_V9_REFUSAL_REASONS if f"v9_would_reject_attest_{reason}_total" not in text]
    assert not missing, f"series never registered: {missing}"


def test_p3_registration_covers_source_refusal_literals():
    """Anti-drift ratchet: every refusal string literal returned by the v9
    check or counted in the listener must appear in the registration list —
    a new refusal added without registration fails here, not in the fleet."""
    v9_src = (SRC / "remote_attestation_v9.py").read_text()
    listener_src = (SRC / "remote_attestation_listener.py").read_text()
    # refusal literals are snake_case strings returned or assigned as refusals
    literals = set(re.findall(r'return "([a-z][a-z0-9_]+)"', v9_src))
    literals |= set(re.findall(r'refusal = "([a-z][a-z0-9_]+)"', listener_src))
    # string literals that are not refusal reasons would break this scan —
    # the allowlist is deliberately empty today; add with justification only
    non_refusal_allowlist: set[str] = set()
    uncovered = sorted(lit for lit in literals - non_refusal_allowlist if lit not in listener.ATTEST_V9_REFUSAL_REASONS)
    assert not uncovered, f"refusal literals missing from ATTEST_V9_REFUSAL_REASONS: {uncovered}"
    # guard against the scan itself silently going vacuous
    assert len(literals) >= 15, f"literal scan looks broken — only {len(literals)} found"


def test_p4_real_increment_lands_on_registered_series():
    """When the event does fire, the increment lands on the already-existing
    series — registration and wiring compose."""
    before = metrics_registry.render_prometheus()
    assert "v9_would_reject_attest_not_at_parent_total 0.0" in before
    metrics_registry.increment("v9_would_reject_attest_not_at_parent_total")
    after = metrics_registry.render_prometheus()
    assert "v9_would_reject_attest_not_at_parent_total 1.0" in after
    # restore the zero state for other tests sharing the process registry
    metrics_registry.increment("v9_would_reject_attest_not_at_parent_total", -1.0)
