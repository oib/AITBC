"""#4152 (AUDIT-MCPS-CALL-AITBC-HTTP-AUTH-ENV-ARGUMENT-IGNORED-1):
``call_aitbc_http`` documented ``auth_env`` as the remote env file to source
for ``auth='miner'`` but ``_run_http`` ignored it. ``_run_http`` now forwards
``--auth-env`` for miner auth; the CLI side is pinned in
``cli/tests/test_http_auth_env_4152.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aitbc_mcp_server as mcp_server  # noqa: E402


class TestMcpForwardsAuthEnv:
    def _drive(self, auth: str, auth_env: str):
        spy = mock.Mock(return_value={"ok": True})
        with mock.patch.object(mcp_server, "_run_aitbc_cli", spy):
            mcp_server._run_http("hub", "coordinator-api", "v1/ping", "GET", None, None, 30, auth, auth_env)
        return spy.call_args.args[4]

    def test_miner_without_auth_env_omits_flag(self):
        """Default miner call must not emit a bare --auth-env (None → flag-only token)."""
        options = self._drive("miner", None)
        assert options["auth"] == "miner"
        assert "auth-env" not in options

    def test_miner_forwards_auth_env(self):
        options = self._drive("miner", "/etc/aitbc/custom.env")
        assert options["auth"] == "miner"
        assert options["auth-env"] == "/etc/aitbc/custom.env"

    def test_rpc_does_not_forward_auth_env(self):
        options = self._drive("rpc", "/etc/aitbc/custom.env")
        assert options["auth"] == "rpc"
        assert "auth-env" not in options

    def test_none_does_not_forward_auth_env(self):
        options = self._drive("none", "/etc/aitbc/custom.env")
        assert "auth" not in options
        assert "auth-env" not in options
