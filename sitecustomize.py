"""Interpreter-startup shim: keep httpx's CLI extras out of service RSS.

httpx 0.28's package ``__init__`` eagerly runs ``from ._main import main``.
When rich/click/pygments are installed that pulls the whole CLI stack —
~6.5MiB RSS measured — into every process that merely *imports* httpx as a
library, which is every AITBC service (MEM-HTTPX-INIT-LEAK-1, #3890).

This module runs via ``site.py``'s sitecustomize hook: the deployment venv's
``aitbc-root.pth`` puts the repo root on ``sys.path``, and no sitecustomize
exists earlier on the path, so every interpreter in the venv executes this
before any application code — and therefore before the first
``import httpx``. Seeding ``sys.modules["httpx._main"]`` with a stub makes
httpx's eager import a no-op; the stub's ``main()`` lazily loads the real
CLI module on demand, so the ``httpx`` console script still works — it just
pays the import cost only when actually invoked.

The install path is four infallible dict/module operations — no I/O, no
optional imports — so it needs no guard that could mask a real startup bug.
"""

from __future__ import annotations

import sys
import types


def _httpx_cli_main() -> None:
    """Run the real httpx CLI, loading its rich/click deps only now."""
    # Drop the stub so the import system loads the real _main.py, which
    # replaces the sys.modules entry; then hand off to its entry point.
    sys.modules.pop("httpx._main", None)
    from httpx._main import main as real_main

    real_main()


def _install() -> None:
    """Seed the stub. Only dict/module ops — nothing here can realistically fail."""
    if "httpx._main" in sys.modules:
        return
    stub = types.ModuleType("httpx._main")
    stub.main = _httpx_cli_main
    sys.modules["httpx._main"] = stub


_install()
