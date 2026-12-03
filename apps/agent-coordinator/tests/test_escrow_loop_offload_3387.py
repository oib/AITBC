"""#3387 pin: async handlers must not call the escrow manager on the loop.

The manager's RLock used to be held across 15 s chain RPCs, and async
handlers in ``tasks.py`` plus the ``messages.py`` task_result/task_attest
evidence stamp called it directly — one slow RPC froze every route,
websocket and heartbeat (#1750 residual). Manager transitions now run
unlocked-RPC/commit-under-lock internally, and every remaining
get/persist/transition call in an ``async def`` must go through
``asyncio.to_thread``.

This is an AST source pin in the repo's established style: it walks every
``async def`` in the two routers and fails on any direct invocation of an
escrow-manager method or escrow-touching helper that is not an argument
of ``asyncio.to_thread``. Sync ``def`` handlers are exempt — FastAPI
already runs them in the threadpool.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_ROUTER_DIR = Path(__file__).resolve().parents[1] / "src" / "agent_app" / "routers"

# Methods on the PaymentEscrow manager that do store I/O or chain work.
_ESCROW_METHODS = {
    "lock",
    "release",
    "refund",
    "expire_stale",
    "get_escrow",
    "get_escrow_for_task",
    "get_all_escrows",
    "get_escrows_by_status",
    "create_escrow",
    "persist_entry",
    "persist_terminal",
    "mark_distributed",
    "adopt_chain_lock",
    "refund_orphaned",
    "get_terminal_escrows",
    "stamp_terminal",
    "demote_unsealed_settle",
}

# Sync helpers that touch the manager/store — direct calls from async
# code are the same offense as calling the manager itself.
_ESCROW_HELPERS = {
    "_admin_settle_entry",
    "_record_reinvest_outcome",
    "_escrow_state_for_task",
    "_note_task_escrow_evidence",
    "_bound_escrow_entry",
    "_lock_escrow_on_chain",
    "_lock_escrow_on_chain_with_retry",
    "_create_task_escrow",
    "_reconcile_entry_lock",
    "_reconcile_entry_settlement",
}


def _is_to_thread_arg(call: ast.Call, ancestors: list[ast.AST]) -> bool:
    """True when ``call`` sits inside an offload call's argument list.

    ``asyncio.to_thread`` (default executor) or ``run_blocking``
    (dedicated bounded pool, #3905) both satisfy the offload invariant.
    """
    for parent in ancestors:
        if not isinstance(parent, ast.Call):
            continue
        func = parent.func
        if isinstance(func, ast.Attribute) and func.attr == "to_thread":
            return True
        if isinstance(func, ast.Name) and func.id == "run_blocking":
            return True
    return False


_ESCROW_RECEIVERS = {"state", "escrow_mgr", "escrow", "mgr", "payment_escrow", "entry"}


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _is_escrow_receiver(func: ast.expr, name: str) -> bool:
    if name in _ESCROW_HELPERS:
        return True
    if not isinstance(func, ast.Attribute):
        return False
    if isinstance(func.value, ast.Name):
        return func.value.id in _ESCROW_RECEIVERS
    return isinstance(func.value, ast.Attribute) and func.value.attr == "payment_escrow"


def _ancestors(call: ast.AST, parents: dict[ast.AST, ast.AST]) -> list[ast.AST]:
    chain: list[ast.AST] = []
    cur: ast.AST | None = call
    while cur is not None:
        chain.append(cur)
        cur = parents.get(cur)
    return chain


def _escrow_calls_on_loop(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(node):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            name = _call_name(sub.func)
            if (name not in _ESCROW_METHODS and name not in _ESCROW_HELPERS) or not _is_escrow_receiver(sub.func, name):
                continue
            if _is_to_thread_arg(sub, _ancestors(sub, parents)):
                continue
            offenders.append(f"{path.name}:{node.name}:{sub.lineno} {name}(")
    return offenders


@pytest.mark.parametrize("router", ["tasks.py", "messages.py"])
def test_no_escrow_calls_on_event_loop(router: str) -> None:
    offenders = _escrow_calls_on_loop(_ROUTER_DIR / router)
    assert not offenders, "escrow manager calls must go through asyncio.to_thread in async handlers:\n" + "\n".join(offenders)
