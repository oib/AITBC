"""#4156 (AUDIT-MCPS-FORCE-SYNC-CHAIN-MISSING-AUTH-RPC-1):
``force_sync_chain`` called ``POST /rpc/force-sync`` without ``auth="rpc"`` —
the route is gated by ``verify_rpc_api_key`` so every call 403'd. The fix
passes ``auth="rpc"``; this file pins the auth mode of *every* mutating RPC
HTTP tool so the next gated-route addition can't silently ship unauthenticated
(the #1953 regression test covers read tools only).

Expectation basis: gated ops routes (force-sync, import/export-chain,
chains/*, islands/*, contracts, bridge-ledger, settlement, identity,
governance, gpu register/allocate, escrow, bounty, agent-staking) require
``auth="rpc"``. Public signed-payload submission routes (transaction,
transactions/market, market/create, swap, cross-chain/bridge, bridge/*,
register-account, staking/stake|unstake — deliberately ungated per
``routers/staking.py``) stay ``"none"``.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path
from typing import Any

import pytest

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

import aitbc_mcp_governance_tools as governance_tools  # noqa: E402
import aitbc_mcp_rpc_tools as rpc_tools  # noqa: E402
import aitbc_mcp_rpc_tools_bridge as rpc_tools_bridge  # noqa: E402

# eth_bridge_withdraw_submit lives in the bridge module but delegates to the
# shared _http_write_tool, so rpc_tools' patched _run_http captures it.

# tool -> expected auth mode emitted to _run_http
EXPECTED_AUTH: dict[str, str] = {
    # public signed-payload submission routes — deliberately ungated
    "submit_blockchain_transaction": "none",
    "submit_market_transaction": "none",
    "create_market_listing": "none",
    "stake_tokens": "none",
    "unstake_tokens": "none",
    "create_cross_chain_swap": "none",
    "create_cross_chain_bridge": "none",
    "bridge_lock": "none",
    "bridge_confirm": "none",
    "bridge_unlock": "none",
    "register_account": "none",
    # gated ops routes — verify_rpc_api_key
    "register_gpu": "rpc",
    "allocate_gpu": "rpc",
    "register_agent_identity": "rpc",
    "create_governance_proposal": "rpc",
    "cast_governance_vote": "rpc",
    "execute_governance_proposal": "rpc",
    "create_escrow": "rpc",
    "release_escrow": "rpc",
    "refund_escrow": "rpc",
    "force_sync_chain": "rpc",
    "create_agent_stake": "rpc",
    "add_agent_stake": "rpc",
    "unbond_agent_stake": "rpc",
    "complete_agent_stake": "rpc",
    "deploy_bounty": "rpc",
    "submit_bounty": "rpc",
    "verify_bounty": "rpc",
    "dispute_bounty": "rpc",
    "expire_bounty": "rpc",
    # non-blockchain-rpc services — auth model differs, not "rpc"
    "register_ipfs_rental_token": "none",
}

# tools outside rpc_tools that share _http_write_tool -> rpc_tools._run_http
_EXTERNAL_TOOLS: list[tuple[Any, str, str]] = [
    (rpc_tools_bridge.eth_bridge_withdraw_submit, "eth_bridge_withdraw_submit", "none"),
]


def _dummy_for(annotation: Any, name: str) -> Any:
    if name == "token_file":
        return None  # special-cased below
    text = str(annotation)
    if "dict" in text or "Any" in text:
        return {}
    if "int" in text or "float" in text or "Decimal" in text:
        return 1
    if "bool" in text:
        return True
    return "x"


def _drive(tool: Any, module: Any, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call a mutating tool with dummy args; capture the auth passed to _run_http."""
    sig = inspect.signature(tool)
    kwargs: dict[str, Any] = {}
    for pname, param in sig.parameters.items():
        if param.default is not inspect.Parameter.empty:
            continue
        kwargs[pname] = _dummy_for(param.annotation, pname)
    kwargs.update({"dry_run": False, "confirm": True, "host": "hub"})
    if extra:
        kwargs.update(extra)
    captured: dict[str, Any] = {}

    def fake(*args: Any, **fkwargs: Any) -> dict[str, Any]:
        # _run_http(host, service, path, method, params, body, timeout, auth=...)
        captured["auth"] = fkwargs.get("auth", args[7] if len(args) > 7 else "none")
        captured["service"] = args[1] if len(args) > 1 else fkwargs.get("service")
        captured["path"] = args[2] if len(args) > 2 else fkwargs.get("path")
        return {"ok": True}

    orig_run_http = module._run_http
    orig_host_for_role = module._host_for_role
    module._run_http = fake
    module._host_for_role = lambda role, host_override=None: "hub"
    try:
        tool(**kwargs)
    finally:
        module._run_http = orig_run_http
        module._host_for_role = orig_host_for_role
    return captured


@pytest.mark.parametrize("tool_name", sorted(EXPECTED_AUTH))
def test_mutating_rpc_tool_auth_mode(tool_name: str, tmp_path, monkeypatch) -> None:
    # #5251: the governance family lives in aitbc_mcp_governance_tools now —
    # the shared _http_write_tool still resolves _run_http in rpc_tools'
    # namespace, so the capture machinery is unchanged either way.
    tool = getattr(rpc_tools, tool_name, None) or getattr(governance_tools, tool_name)
    extra = None
    if tool_name == "register_ipfs_rental_token":
        # #4155: _read_secret_file only reads under AITBC_MCP_SECRETS_DIR.
        monkeypatch.setenv("AITBC_MCP_SECRETS_DIR", str(tmp_path))
        token_file = tmp_path / "rental-token.json"
        token_file.write_text('{"token": "t"}')
        extra = {"token_file": str(token_file)}
    captured = _drive(tool, rpc_tools, extra)
    assert captured.get("auth") == EXPECTED_AUTH[tool_name], (
        f"{tool_name} -> {captured.get('path')} emits auth={captured.get('auth')!r}, expected {EXPECTED_AUTH[tool_name]!r}"
    )


@pytest.mark.parametrize(
    "tool,name,expected",
    _EXTERNAL_TOOLS,
    ids=[name for _tool, name, _expected in _EXTERNAL_TOOLS],
)
def test_external_mutating_tool_auth_mode(tool: Any, name: str, expected: str) -> None:
    captured = _drive(tool, rpc_tools)
    assert captured.get("auth") == expected


def test_force_sync_chain_sends_rpc_auth() -> None:
    """Headline: the #4156 regression itself."""
    captured = _drive(rpc_tools.force_sync_chain, rpc_tools)
    assert captured["path"] == "force-sync"
    assert captured["auth"] == "rpc"
