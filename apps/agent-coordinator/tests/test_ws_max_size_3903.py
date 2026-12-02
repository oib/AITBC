"""MEM-WS-BOUNDS-1 (#3903): agent-coordinator uvicorn websocket cap.

The service ran with uvicorn's 16MiB ``ws_max_size`` default — one peer
could buffer huge frames per connection. ``main()`` must pass an explicit
cap.
"""

from __future__ import annotations


def test_main_passes_ws_max_size(monkeypatch) -> None:
    import uvicorn

    from agent_app import main as agent_main

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: calls.append((a, kw)))
    agent_main.main(bind_host="127.0.0.1")
    assert calls and calls[0][1]["ws_max_size"] == 1024 * 1024
