"""#4501: coordinator chain-id resolution honors the fleet CHAIN_ID convention.

The fleet writes CHAIN_ID everywhere (blockchain-node, wallet, p2p all read
it); the coordinator read only DEFAULT_CHAIN_ID and silently fell back to
the "ait-hub" default, so executors registered with the wrong chain and
chain-filtered discovery exact-matched them out of every candidacy.
"""

from __future__ import annotations

import importlib

import pytest


def _fresh_settings(monkeypatch: pytest.MonkeyPatch, env: dict[str, str | None]) -> str:
    for key in ("DEFAULT_CHAIN_ID", "CHAIN_ID"):
        if env.get(key) is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, env[key] or "")
    import agent_app.config as cfg

    importlib.reload(cfg)
    return cfg.Settings().default_chain_id


def test_default_chain_id_wins_when_both_set(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _fresh_settings(monkeypatch, {"DEFAULT_CHAIN_ID": "chain-a", "CHAIN_ID": "chain-b"}) == "chain-a"


def test_chain_id_convention_is_honored(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _fresh_settings(monkeypatch, {"CHAIN_ID": "aitbc-test-1"}) == "aitbc-test-1"


def test_bare_default_when_neither_set(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _fresh_settings(monkeypatch, {}) == "ait-hub"
