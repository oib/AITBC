"""#4440 pins: ChainSettings env_file CHAIN_ID mismatch guard.

The island stall happened because ``env_file`` silently supplied
main-chain values to island processes — invisible in ``/proc/environ``.
The startup guard logs the loaded env files and errors when the env
file's CHAIN_ID disagrees with the effective ``chain_id``.
"""

from __future__ import annotations

import logging

import pytest

from aitbc_chain.config import ChainSettings
import aitbc_chain.config as chain_config


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    """Point ChainSettings' env_file at a tmp file per test.

    ``model_config`` is built once at class definition, so the pydantic
    source and the guard's ``_CHAIN_ENV_FILES`` view must both be patched
    for the env file to actually load.
    """

    def _set(lines: list[str]) -> None:
        path = tmp_path / "chain.env"
        path.write_text("\n".join(lines) + "\n")
        monkeypatch.setattr(chain_config, "_CHAIN_ENV_FILES", [str(path)])
        monkeypatch.setitem(ChainSettings.model_config, "env_file", [str(path)])

    return _set


def test_mismatch_logs_error(env_file, caplog):
    env_file(["CHAIN_ID=bc-2", "BLOCK_TIME_SECONDS=5"])
    with caplog.at_level(logging.INFO):
        ChainSettings(chain_id="bc-2-island-1")
    assert any(
        "disagrees with effective" in r.message and "bc-2-island-1" in r.message
        for r in caplog.records
        if r.levelno >= logging.ERROR
    )


def test_match_is_quiet(env_file, caplog):
    env_file(["CHAIN_ID=bc-2-island-1"])
    with caplog.at_level(logging.INFO):
        ChainSettings(chain_id="bc-2-island-1")
    assert not [r for r in caplog.records if "disagrees" in r.message]


def test_env_file_chain_id_supplies_effective(env_file, caplog):
    # No process-env/kwarg override: the env file IS the source, so there
    # is nothing to disagree with.
    env_file(["CHAIN_ID=bc-2"])
    with caplog.at_level(logging.INFO):
        settings = ChainSettings()
    assert settings.chain_id == "bc-2"
    assert not [r for r in caplog.records if "disagrees" in r.message]


def test_no_chain_id_in_env_file_is_quiet(env_file, caplog):
    env_file(["BLOCK_TIME_SECONDS=5"])
    with caplog.at_level(logging.INFO):
        ChainSettings(chain_id="bc-2-island-1")
    assert not [r for r in caplog.records if "disagrees" in r.message]


def test_empty_env_file_list_is_quiet(monkeypatch, caplog):
    monkeypatch.setattr(chain_config, "_CHAIN_ENV_FILES", [])
    with caplog.at_level(logging.INFO):
        ChainSettings(chain_id="bc-2-island-1")
    assert not [r for r in caplog.records if "disagrees" in r.message]


def test_loaded_env_files_are_logged(env_file, caplog):
    env_file(["CHAIN_ID=bc-2-island-1"])
    with caplog.at_level(logging.INFO):
        ChainSettings(chain_id="bc-2-island-1")
    assert any("ChainSettings env_file:" in r.message and "chain.env" in r.message for r in caplog.records)
