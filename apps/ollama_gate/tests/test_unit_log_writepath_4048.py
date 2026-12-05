"""#4048: the ollama-gate unit must keep its file log writable.

Since 97a34f9170 (#3686) the unit runs ``ProtectSystem=strict``. Without a
``ReadWritePaths`` entry covering ``/var/log/aitbc`` the gate's rotating log
file silently stopped being written — ``configure_logging`` swallowed the
OSError and kept only the console handler. The siblings (whisper, ffmpeg,
miner, gpu, …) all carry the triple; the gate needs at least the log dir.
"""

from __future__ import annotations

from pathlib import Path

UNIT = Path(__file__).resolve().parents[1] / "aitbc-ollama-gate.service"


def _unit_text() -> str:
    return UNIT.read_text()


def test_unit_has_protect_system_strict() -> None:
    assert "ProtectSystem=strict" in _unit_text()


def test_unit_grants_write_access_to_log_dir() -> None:
    for line in _unit_text().splitlines():
        if line.startswith("ReadWritePaths="):
            paths = line.split("=", 1)[1].split()
            assert "/var/log/aitbc" in paths
            return
    raise AssertionError("no ReadWritePaths entry in aitbc-ollama-gate.service")
