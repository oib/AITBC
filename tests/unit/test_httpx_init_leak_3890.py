"""#3890 MEM-HTTPX-INIT-LEAK-1: httpx's eager CLI import stays out of services.

httpx 0.28 ``__init__`` does ``from ._main import main`` at import time; with
rich/click/pygments installed that loads the CLI stack (~6.5MiB RSS measured)
into every process that only uses httpx as a library. The repo-root
``sitecustomize.py`` runs at interpreter startup (the deploy venv's
``aitbc-root.pth`` puts the checkout on ``sys.path``) and pre-seeds
``sys.modules["httpx._main"]`` with a stub whose ``main()`` lazily loads the
real CLI only when invoked.

Each check runs in a fresh subprocess: the pytest process itself may already
carry rich/click for unrelated reasons.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _fresh_run(code: str, pythonpath: str | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if pythonpath is not None:
        env["PYTHONPATH"] = pythonpath
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=240,
    )


def test_httpx_import_does_not_load_cli_extras() -> None:
    result = _fresh_run(
        "import sys, httpx\n"
        "assert httpx.__version__\n"
        "assert 'rich' not in sys.modules, 'rich leaked via httpx.__init__'\n"
        "assert 'click' not in sys.modules, 'click leaked via httpx.__init__'\n"
        "assert not any(m == 'pygments' or m.startswith('pygments.') for m in sys.modules), "
        "'pygments leaked via httpx.__init__'\n"
        "print('OK')",
        pythonpath=str(_REPO_ROOT),
    )
    assert result.returncode == 0, f"shimmed import failed:\n{result.stdout}\n{result.stderr}"
    assert "OK" in result.stdout


def test_httpx_main_still_lazy_loads_real_cli() -> None:
    """The console-script entry point must still reach the real CLI."""
    result = _fresh_run(
        "import sys, httpx\n"
        "assert 'rich' not in sys.modules\n"
        "sys.argv = ['httpx', '--help']\n"
        "try:\n"
        "    httpx.main()\n"
        "except SystemExit as e:\n"
        "    assert e.code in (0, None), e.code\n"
        "assert 'rich' in sys.modules, 'lazy CLI path did not load rich'\n"
        "print('OK')",
        pythonpath=str(_REPO_ROOT),
    )
    assert result.returncode == 0, f"lazy CLI path failed:\n{result.stdout}\n{result.stderr}"
    assert "OK" in result.stdout


def test_control_without_shim_httpx_loads_cli_extras() -> None:
    """Without sitecustomize the upstream leak reproduces — the pin is real.

    ``-S`` skips site.py entirely: no .pth paths, no sitecustomize — then
    site-packages is added back by hand so httpx still imports. This stays
    valid after the shim lands on main (the venv .pth would otherwise arm it
    for every subprocess regardless of PYTHONPATH).
    """
    import sysconfig

    purelib = sysconfig.get_paths()["purelib"]
    code = (
        f"import sys; sys.path.insert(0, {purelib!r}); import httpx\n"
        "assert 'rich' in sys.modules or 'click' in sys.modules, 'expected the upstream leak'\n"
        "print('OK')"
    )
    result = subprocess.run(
        [sys.executable, "-S", "-c", code],
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert result.returncode == 0, f"control run failed:\n{result.stdout}\n{result.stderr}"
    assert "OK" in result.stdout
