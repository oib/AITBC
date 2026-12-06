"""#4274: the Makefile must define `ci:` exactly once.

GNU make unions prerequisites across repeated target rules, so a second
`ci:` line is a stale subset that silently merges into the first — every
gate-list edit then has to touch both, and the copy that misses an edit
still *looks* like the gate. The duplicate already drifted once (it lacked
`coverage-ratchet` and `module-size-ratchet`).
"""

from pathlib import Path

MAKEFILE = Path(__file__).resolve().parents[2] / "Makefile"


def test_ci_target_is_defined_once():
    ci_lines = [line for line in MAKEFILE.read_text().splitlines() if line.startswith("ci:")]
    assert len(ci_lines) == 1, f"expected exactly one `ci:` definition, found {len(ci_lines)}"
