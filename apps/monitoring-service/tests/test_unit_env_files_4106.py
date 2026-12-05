"""#4106: aitbc-monitoring.service must not load fleet env files.

The service reads no variable from ``blockchain.env``/``node.env`` — yet
the unit loaded both, parking ``FOLLOWER_API_KEY`` (and ``INFURA_API_KEY``
on hub1) in the network-facing process's environment. The unit now
carries no ``EnvironmentFile=`` lines; this pin keeps it that way and
checks the PATH dedup that landed with the cleanup.
"""

from __future__ import annotations

from pathlib import Path

UNIT = Path(__file__).resolve().parents[1] / "aitbc-monitoring.service"


def test_unit_loads_no_env_files():
    lines = [line.strip() for line in UNIT.read_text().splitlines()]
    env_files = [line for line in lines if line.startswith("EnvironmentFile=")]
    # An empty ``EnvironmentFile=`` reset is allowed only to *clear* a
    # drop-in's list — the shipped unit must not reference any env file.
    assert env_files == [], env_files


def test_unit_path_has_no_duplicate_entries():
    for line in UNIT.read_text().splitlines():
        if line.startswith("Environment=PATH="):
            entries = line.split("=", 1)[1].split(":")
            assert len(entries) == len(set(entries)), entries
            break
    else:  # pragma: no cover - the unit always sets PATH
        raise AssertionError("no PATH entry in unit")


def test_unit_readwritepaths_not_duplicated():
    lines = [line.strip() for line in UNIT.read_text().splitlines()]
    rw = [line for line in lines if line.startswith("ReadWritePaths=")]
    assert len(rw) == 1, rw
