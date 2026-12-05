"""#4164 (AUDIT-MCPS-LIQUIDITY-STAKES-POOL-FILTER-REFUSED-AND-NEVER-APPLIED-1):

``get_liquidity_stakes(pool_id=…)`` appended ``?pool_id=`` to the request
path, which the http-path validator refuses — the documented pool filter
failed on every call, and the stakes route has no pool filter anyway. The
tool now fetches ``liquidity/stakes/{address}`` and filters the returned
``stakes`` list by ``pool_id`` in-tool (each stake carries its pool_id).
"""

from __future__ import annotations

import json
import sys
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

import aitbc_mcp_liquidity_tools as liquidity_tools  # noqa: E402


def _stakes_response() -> dict:
    return {
        "success": True,
        "chain_id": "test",
        "address": "0xabc",
        "stakes": [
            {"stake_id": "s1", "pool_id": "main", "amount": "10"},
            {"stake_id": "s2", "pool_id": "alt", "amount": "20"},
            {"stake_id": "s3", "pool_id": "main", "amount": "30"},
        ],
    }


class TestPoolIdFilter:
    def _call(self, pool_id: str | None):
        spy = mock.Mock(return_value=_stakes_response())
        with mock.patch.object(liquidity_tools, "_run_http", spy):
            out = liquidity_tools.get_liquidity_stakes("0xabc", pool_id=pool_id, role="hub")
        return json.loads(out), spy

    def test_pool_id_filters_stakes(self):
        result, spy = self._call("main")
        assert [s["stake_id"] for s in result["stakes"]] == ["s1", "s3"]
        # The request path stays clean — no "?pool_id=" suffix the validator refuses.
        assert spy.call_args.args[2] == "liquidity/stakes/0xabc"
        assert "?" not in spy.call_args.args[2]

    def test_no_pool_id_returns_all_stakes(self):
        result, _ = self._call(None)
        assert [s["stake_id"] for s in result["stakes"]] == ["s1", "s2", "s3"]

    def test_unknown_pool_id_returns_empty_list(self):
        result, _ = self._call("nonexistent")
        assert result["stakes"] == []
        assert result["success"] is True

    def test_error_response_passes_through_unfiltered(self):
        spy = mock.Mock(return_value={"error": "boom"})
        with mock.patch.object(liquidity_tools, "_run_http", spy):
            out = liquidity_tools.get_liquidity_stakes("0xabc", pool_id="main", role="hub")
        parsed = json.loads(out)
        assert parsed["error"] == "boom"
        assert "stakes" not in parsed

    def test_response_without_stakes_key_passes_through(self):
        spy = mock.Mock(return_value={"success": True, "stakes": "not-a-list"})
        with mock.patch.object(liquidity_tools, "_run_http", spy):
            out = liquidity_tools.get_liquidity_stakes("0xabc", pool_id="main", role="hub")
        assert json.loads(out)["stakes"] == "not-a-list"
