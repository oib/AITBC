"""#4568: canonical file handlers must survive service startup.

Python 3.13's ``logging.config.dictConfig()`` closes every pre-existing
handler before applying the new config. Uvicorn runs that dictConfig by
default, so the rotating file handler installed by ``configure_logging()``
was closed before explorer emitted anything; it stayed attached in name only
until a later root record reopened it. ``log_config=None`` keeps uvicorn's
level control while leaving the canonical AITBC handler tree intact.

Hermes had a second, independent failure: its strict systemd sandbox made
``/var/log/aitbc`` read-only, so the handler could not be created even though
the root-owned ``ExecStartPre`` prepared the directory ownership.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

UVICORN_ENTRYPOINTS = (
    "apps/blockchain-explorer/main.py",
    "apps/hermes_agent/main.py",
)


def _uvicorn_run_calls(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "uvicorn"
    ]


def test_uvicorn_run_does_not_reconfigure_over_canonical_logging() -> None:
    for relpath in UVICORN_ENTRYPOINTS:
        calls = _uvicorn_run_calls(REPO / relpath)
        assert calls, f"{relpath} no longer calls uvicorn.run()"
        for call in calls:
            kwargs = {kw.arg: kw.value for kw in call.keywords}
            log_config = kwargs.get("log_config")
            assert isinstance(log_config, ast.Constant) and log_config.value is None, (
                f"{relpath} must pass log_config=None; uvicorn's default dictConfig closes "
                "the configure_logging() file handler before startup"
            )


def test_hermes_unit_can_write_service_log_tree() -> None:
    unit = (REPO / "apps/hermes_agent/aitbc-hermes-agent.service").read_text(encoding="utf-8")
    read_write_lines = [line.split("=", 1)[1].split() for line in unit.splitlines() if line.startswith("ReadWritePaths=")]
    assert read_write_lines, "hermes unit lost its ReadWritePaths sandbox hole"
    assert any("/var/log/aitbc" in paths for paths in read_write_lines), (
        "ProtectSystem=strict makes /var/log/aitbc read-only unless the unit names it in ReadWritePaths"
    )
