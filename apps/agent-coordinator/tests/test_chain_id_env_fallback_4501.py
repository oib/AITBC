"""#4501: coordinator chain-id resolution honors the fleet CHAIN_ID convention.

The fleet writes CHAIN_ID everywhere (blockchain-node, wallet, p2p all read
it); the coordinator read only DEFAULT_CHAIN_ID and silently fell back to
the "ait-hub" default, so executors registered with the wrong chain and
chain-filtered discovery exact-matched them out of every candidacy.

The probes run in a subprocess with an explicitly scrubbed environment:
the class-body ``os.getenv`` defaults evaluate at import time, and any
in-process reload of ``agent_app.config`` would replace the module-global
``settings`` object other suites hold references to — contaminating the
rest of the test session (the needs-rework feedback). A subprocess is
hermetic by construction: nothing in the parent process is touched.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"

_PROBE = "from agent_app.config import Settings; print(Settings().default_chain_id)"


def _resolve_chain_id(env_updates: dict[str, str]) -> str:
    env = dict(os.environ)
    # Scrub first: the runner's own environment must not leak into the probe.
    env.pop("DEFAULT_CHAIN_ID", None)
    env.pop("CHAIN_ID", None)
    env.update(env_updates)
    env["PYTHONPATH"] = str(_SRC)
    out = subprocess.run(
        [sys.executable, "-c", _PROBE],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return out.stdout.strip()


def test_default_chain_id_wins_when_both_set() -> None:
    assert _resolve_chain_id({"DEFAULT_CHAIN_ID": "chain-a", "CHAIN_ID": "chain-b"}) == "chain-a"


def test_chain_id_convention_is_honored() -> None:
    assert _resolve_chain_id({"CHAIN_ID": "aitbc-test-1"}) == "aitbc-test-1"


def test_bare_default_when_neither_set() -> None:
    assert _resolve_chain_id({}) == "ait-hub"
