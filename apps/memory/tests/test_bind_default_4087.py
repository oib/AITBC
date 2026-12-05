"""#4087: apps/memory is dormant — no unit is shipped — so its bind
default must be loopback, not the 0.0.0.0 a deployed service would pin
in its unit."""

from __future__ import annotations

from memory_app.config import Settings


def test_default_bind_is_loopback() -> None:
    assert Settings().app_host == "127.0.0.1"
