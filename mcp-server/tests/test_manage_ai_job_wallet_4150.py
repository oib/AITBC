"""#4150 (AUDIT-MCPS-MANAGE-AI-JOB-CANCEL-WALLET-OPTION-NOT-IN-CLI-1):
``manage_ai_job(action="cancel", wallet=…)`` forwarded ``--wallet`` to
``aitbc ai cancel``, which has no such option — the CLI exited with a usage
error and the cancel never ran. The dead ``wallet`` parameter is removed
and cancel forwards only options the CLI actually accepts.
"""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aitbc_mcp_server as mcp_server  # noqa: E402
import aitbc_mcp_mutating_tools as mutating  # noqa: E402


def _drive(**kwargs):
    """Drive manage_ai_job with a pinned target and confirm=true."""
    spy = mock.Mock(return_value={"ok": True})
    with (
        mock.patch.object(mutating, "_host_for_role", lambda role, host_override=None: "hub"),
        mock.patch.object(mutating, "_run_aitbc_cli", spy),
    ):
        out = json.loads(
            mcp_server.manage_ai_job(
                dry_run=False,
                confirm=True,
                **kwargs,
            )
        )
    return out, spy


class TestCancelWalletOptionRemoved:
    def test_signature_has_no_wallet_param(self):
        """The dead parameter is gone from the tool schema entirely."""
        assert "wallet" not in inspect.signature(mcp_server.manage_ai_job).parameters

    def test_cancel_forwards_no_wallet_option(self):
        """cancel emits only options aitbc ai cancel accepts."""
        _, spy = _drive(action="cancel", job_id="job-1")
        options = spy.call_args.args[4]
        assert "wallet" not in options
        assert set(options) <= {"job-id", "refund", "reason", "coordinator-url"}

    def test_cancel_refund_reason_still_forward(self):
        """The surviving cancel options still reach the CLI."""
        _, spy = _drive(action="cancel", job_id="job-1", refund=True, reason="buyer_requested")
        options = spy.call_args.args[4]
        assert options["job-id"] == "job-1"
        assert "refund" in options
        assert options["reason"] == "buyer_requested"

    def test_accept_and_refund_unaffected(self):
        """accept/refund never took wallet; commands still build."""
        _, spy = _drive(action="accept", job_id="job-2")
        assert spy.call_args.args[1:3] == ("ai", "accept")
        _, spy = _drive(action="refund", job_id="job-3", reason="r")
        options = spy.call_args.args[4]
        assert options["job-id"] == "job-3"
        assert "wallet" not in options
