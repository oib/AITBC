"""#3385 pins — the operator expire-stale route must run the full sweep
sequence, not a bare ``expire_stale``.

The route used to call ``payment_escrow.expire_stale`` directly: no #2744
reject reconcile, no #3085 attestation release pass, no
``skip_task_ids = attested | probe_failed``, and no
``_flag_unattested_expiries`` — so an operator flush refunded escrows
whose buyer already attested delivered work and never set the
unpaid-work flag. The route now delegates to ``_escrow_sweep_pass`` (the
background sweep's own sequence) off the event loop and settles both
sides of the result through the #1749 pending guard.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from agent_app.routers import tasks as tasks_mod


def test_route_delegates_to_full_sweep_pass():
    src = inspect.getsource(tasks_mod.expire_stale_escrows)
    assert "_escrow_sweep_pass" in src
    # The bare manager call is the bug — it must not come back.
    assert "payment_escrow.expire_stale(" not in src
    # The pass does synchronous httpx: off the event loop, settles on it.
    # #3905: offload now goes through the dedicated bounded pool.
    assert "run_blocking" in src or "asyncio.to_thread" in src


@pytest.mark.asyncio
async def test_route_settles_released_and_expired_through_pending_guard(monkeypatch):
    import agent_app.lifespan as lifespan_mod
    from agent_app import state
    from agent_app.config import settings

    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(state, "payment_escrow", object())

    expired_entry = SimpleNamespace(escrow_id="e1", task_id="t-expired")
    released_ids = ["t-released"]
    monkeypatch.setattr(lifespan_mod, "_escrow_sweep_pass", lambda mgr: ([expired_entry], released_ids))

    calls: list[tuple[str, bool, str | None]] = []

    def _settle(task_id: str, success: bool, error_message: str | None = None) -> bool:
        calls.append((task_id, success, error_message))
        return True

    monkeypatch.setattr(tasks_mod, "_settle_load_balancer_assignment", _settle)

    result = await tasks_mod.expire_stale_escrows(request=None, principal=None)

    assert result["expired_count"] == 1
    assert result["escrow_ids"] == ["e1"]
    assert result["released_count"] == 1
    assert result["released_task_ids"] == ["t-released"]
    # Released attested work settles success; expired work settles failure —
    # both through the pending guard, released first like the sweep.
    assert calls == [("t-released", True, None), ("t-expired", False, "escrow_expired")]
