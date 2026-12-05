"""Single source for the service version string (#3469).

The FastAPI app, the health payload and the root endpoint all reported a
hard-coded ``"1.0.0"`` while ``pyproject.toml`` said ``0.1.0``. Prefer the
installed distribution metadata; when the package is imported from a
source tree without an install (tests, PYTHONPATH deployments), fall back
to the ``[tool.poetry]`` version in the app's own ``pyproject.toml``.
"""

from __future__ import annotations

import importlib.metadata
import tomllib
from functools import lru_cache
from pathlib import Path

_PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


@lru_cache(maxsize=1)
def service_version() -> str:
    """Return the agent-coordinator version, never a stale literal."""
    try:
        return importlib.metadata.version("aitbc-agent-coordinator")
    except importlib.metadata.PackageNotFoundError:
        pass
    try:
        data = tomllib.loads(_PYPROJECT.read_text())
        return str(data["tool"]["poetry"]["version"])
    # a missing/unreadable pyproject must not break startup
    except Exception:  # noqa: BLE001
        return "unknown"
