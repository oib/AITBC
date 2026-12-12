"""#4581: shared-helper RPC literals must fan out to EVERY Click caller.

``cli/aitbc_cli/utils/tx_history.py`` carries the ``/rpc/transactions``
and ``/rpc/pending`` literals, and both ``bounty status`` and
``agent-staking status`` import its helpers — but the route-map
attribution resolved each literal to only the first Click callback the
breadth-first walk reached, so the generated map credited one command and
left the other bare (at the row's minting, ``bounty status`` showed
neither literal). The doc then lies about which commands touch money
reads — exactly what the map exists to answer.

The pin: the real scan attributes both literals to both commands, and a
helper with a single caller still attributes to exactly that one (the
fan-out must not invent extra callers).
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "docs"))

import gen_doc_mesh  # noqa: E402


def test_shared_helper_literals_fan_out_to_every_command_caller():
    by_cmd, _loose = gen_doc_mesh.parse_cli_calls()
    bounty = by_cmd.get(("bounty", "status"), set())
    staking = by_cmd.get(("agent-staking", "status"), set())
    for literal in ("/rpc/transactions", "/rpc/pending"):
        assert literal in bounty, f"{literal} missing from bounty status: {sorted(bounty)}"
        assert literal in staking, f"{literal} missing from agent-staking status: {sorted(staking)}"


def test_single_caller_attribution_is_not_diluted():
    """The fan-out must attribute to exactly the real callers — a literal
    owned inside a command's own module must not spread to unrelated
    commands that never reach it."""
    by_cmd, _loose = gen_doc_mesh.parse_cli_calls()
    staking = by_cmd.get(("agent-staking", "stake"), set())
    bounty_submit = by_cmd.get(("bounty", "submit"), set())
    # /rpc/agent-staking/stake is the staking command's own literal; bounty
    # commands never reach it.
    assert any(r.startswith("/rpc/agent-staking/stake") for r in staking)
    assert not any(r.startswith("/rpc/agent-staking/") for r in bounty_submit)
