"""#4167 (AUDIT-MCPS-GENERATE-ZK-PROOF-TIMEOUT-TEXT-EXCEEDS-SERVER-LIMIT-1):

``generate_zk_proof`` advertised "60-180s" with a 180 s default and 300 s
maximum, but the coordinator aborts proving at ``COORDINATOR_ZK_PROVE_TIMEOUT_SECONDS``
(default 120 s) and answers 504 — the larger budgets were never reached.
The tool now defaults to 120 s, caps at 120 s, and says what the server
limit is. ``_run_http`` also gives the SSH subprocess budget a margin over
the CLI's ``--timeout`` so the CLI's own timeout message reaches the caller.
"""

from __future__ import annotations

import sys
import typing
from pathlib import Path
from unittest import mock

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

import aitbc_mcp_server as mcp_server  # noqa: E402

mcp_server._HOSTS_CONFIG = {
    "roles": {"hub": "hub", "customer": "node0", "shop": "node2"},
    "default_host": "hub",
    "ssh_user": "",
}

import aitbc_mcp_zk_tools as zk_tools  # noqa: E402


def _field_meta(fn: object, param: str) -> list[object]:
    hints = typing.get_type_hints(fn, include_extras=True)  # type: ignore[arg-type]
    ann = hints[param]
    metas: list[object] = list(getattr(ann, "__metadata__", ()))
    for meta in list(metas):
        metas.extend(getattr(meta, "metadata", []) or [])
    return metas


class TestTimeoutSchema:
    def test_default_is_coordinator_prove_limit(self):
        import inspect

        assert inspect.signature(zk_tools.generate_zk_proof).parameters["timeout"].default == 120

    def test_range_capped_at_prove_limit(self):
        metas = _field_meta(zk_tools.generate_zk_proof, "timeout")
        ge = [getattr(m, "ge", None) for m in metas]
        le = [getattr(m, "le", None) for m in metas]
        assert 30 in ge
        assert 120 in le
        assert 300 not in le

    def test_description_names_the_server_limit(self):
        metas = _field_meta(zk_tools.generate_zk_proof, "timeout")
        texts = [str(getattr(m, "description", "")) for m in metas]
        assert any("COORDINATOR_ZK_PROVE_TIMEOUT_SECONDS" in t and "120" in t for t in texts)


class TestRunHttpSubprocessMargin:
    def _drive(self, timeout: int):
        spy = mock.Mock(return_value={"ok": True})
        with mock.patch.object(mcp_server, "_run_aitbc_cli", spy):
            mcp_server._run_http("hub", "coordinator-api", "v1/zk/generate", "POST", None, {"a": 1}, timeout, auth="miner")
        return spy.call_args

    def test_cli_timeout_and_subprocess_budget_differ(self):
        call = self._drive(120)
        options = call.args[4]
        assert options["timeout"] == "120"
        # The subprocess outlives the CLI's own timeout so its error message
        # reaches the caller instead of a bare kill.
        assert call.kwargs["timeout"] == 120 + mcp_server._REMOTE_CLI_TIMEOUT_MARGIN
        assert call.kwargs["timeout"] > int(options["timeout"])

    def test_generate_zk_proof_default_flows_120(self):
        spy = mock.Mock(return_value={"ok": True})
        with mock.patch.object(mcp_server, "_run_aitbc_cli", spy):
            zk_tools.generate_zk_proof(circuit_name="receipt_model", inputs={"x": "1"}, role="hub")
        options = spy.call_args.args[4]
        assert options["timeout"] == "120"
        assert spy.call_args.kwargs["timeout"] == 120 + mcp_server._REMOTE_CLI_TIMEOUT_MARGIN
