"""#3100 — bridge threshold/finality settings refuse <=0 at settings load.

A mis-set ``BRIDGE_MULTISIG_THRESHOLD=0`` (or negative) made
``check_threshold``'s ``signers >= required`` comparison true with ZERO
signatures — M-of-N silently became no-signature acceptance on the bridge
release path. ``bridge_min_confirmations``/``bridge_finality_blocks`` had
the same hole one layer down (``confirmation_count >= required`` is
trivially true at 0). The pydantic ``ge=1`` bounds refuse all three at
settings construction — i.e. service start — and ``check_threshold`` /
``check_finality`` themselves fail closed as defense in depth.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

_BOUND_SETTINGS = (
    "BRIDGE_MULTISIG_THRESHOLD",
    "BRIDGE_MIN_CONFIRMATIONS",
    "BRIDGE_FINALITY_BLOCKS",
)


def _settings(**kwargs):
    from aitbc_chain.config import ChainSettings

    return ChainSettings(**kwargs)


@pytest.fixture(autouse=True)
def _clean_bridge_env(monkeypatch):
    for name in _BOUND_SETTINGS:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("env_name", _BOUND_SETTINGS)
@pytest.mark.parametrize("bad", ["0", "-1", "-100"])
def test_nonpositive_threshold_env_refused(monkeypatch, env_name: str, bad: str) -> None:
    monkeypatch.setenv(env_name, bad)
    with pytest.raises(ValidationError):
        _settings()


@pytest.mark.parametrize("env_name", _BOUND_SETTINGS)
def test_nonpositive_threshold_kwarg_refused(env_name: str) -> None:
    field = env_name.lower()
    with pytest.raises(ValidationError):
        _settings(**{field: 0})


def test_multisig_threshold_valid_env_accepted(monkeypatch) -> None:
    monkeypatch.setenv("BRIDGE_MULTISIG_THRESHOLD", "2")
    assert _settings().bridge_multisig_threshold == 2


def test_defaults_are_positive() -> None:
    s = _settings()
    assert s.bridge_multisig_threshold >= 1
    assert s.bridge_min_confirmations >= 1
    assert s.bridge_finality_blocks >= 1
