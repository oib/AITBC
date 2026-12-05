"""#4151 (AUDIT-MCPS-SUBMIT-AI-JOB-WAIT-DEFAULT-TIMEOUT-BUDGET-1):
``submit_ai_job(wait=true)`` without an explicit ``timeout`` gave the remote
CLI run the 120s ``_run_aitbc_cli`` default while ``aitbc ai submit --wait``
waits up to its own 300s default — the subprocess was cut off as timed_out
mid-poll. #1715 sized the budget only for the explicit-timeout case; the
budget now derives from the CLI's real wait window in both cases.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aitbc_mcp_server as mcp_server  # noqa: E402
import aitbc_mcp_mutating_tools as mutating  # noqa: E402


def _drive(**kwargs):
    spy = mock.Mock(return_value={"ok": True})
    with (
        mock.patch.object(mutating, "_host_for_role", lambda role, host_override=None: "hub"),
        mock.patch.object(mutating, "_run_aitbc_cli", spy),
    ):
        out = json.loads(
            mcp_server.submit_ai_job(
                prompt="ping",
                dry_run=False,
                confirm=True,
                **kwargs,
            )
        )
    return out, spy


def _subprocess_timeout(spy) -> int:
    return spy.call_args.kwargs["timeout"]


class TestWaitBudget:
    def test_wait_without_timeout_covers_cli_default(self):
        """Headline: wait=true + timeout unset → budget covers the 300s CLI wait."""
        _, spy = _drive(wait=True)
        assert _subprocess_timeout(spy) == mutating._AI_SUBMIT_WAIT_DEFAULT_S + 30

    def test_wait_with_explicit_timeout_unchanged(self):
        """#1715 behaviour preserved: explicit timeout + 30s overhead."""
        _, spy = _drive(wait=True, timeout=120)
        assert _subprocess_timeout(spy) == 150

    def test_wait_max_timeout(self):
        _, spy = _drive(wait=True, timeout=600)
        assert _subprocess_timeout(spy) == 630

    def test_no_wait_keeps_short_budget(self):
        """Submit-only calls still get the 120s default."""
        _, spy = _drive(wait=False)
        assert _subprocess_timeout(spy) == 120

    def test_timeout_without_wait_still_short(self):
        """A timeout with no --wait is meaningless to the CLI; budget stays 120."""
        _, spy = _drive(wait=False, timeout=300)
        assert _subprocess_timeout(spy) == 120

    def test_wait_flag_and_timeout_still_forwarded(self):
        """The CLI options themselves are unchanged by the budget fix."""
        _, spy = _drive(wait=True, timeout=45)
        options = spy.call_args.args[4]
        assert "wait" in options
        assert options["timeout"] == "45"
