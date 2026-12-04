"""CONSENSUS-STATE-TRANSITION-HEIGHT-CUMULATIVE-1 (#3994).

State-transition pins are cumulative: the effective rule version is the
highest rung whose height is reached, so a lower pin is masked wherever a
higher rung's height is already at or below its own (the #3983 wave pinned
V28=46125 while V29=34868 was live — V28 could never take effect).

Startup now warns on explicitly pinned masked rungs. Warn-only: live hosts
may still carry masked pins and must keep restarting.
"""

from __future__ import annotations

import logging


def _settings(**kwargs):
    from aitbc_chain.config import ChainSettings

    return ChainSettings(**kwargs)


def _masked_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "is masked by" in r.getMessage()]


def test_masked_explicit_pin_warns(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        _settings(state_transition_v28_height=46125, state_transition_v29_height=34868)
    hits = _masked_warnings(caplog)
    assert len(hits) == 1
    assert "V28_HEIGHT=46125" in hits[0]
    assert "V29_HEIGHT=34868" in hits[0]


def test_staged_pins_do_not_warn(caplog) -> None:
    """A lower pin below the next higher pin keeps an active window — no warning."""
    with caplog.at_level(logging.WARNING):
        _settings(state_transition_v28_height=30000, state_transition_v29_height=34868)
    assert _masked_warnings(caplog) == []


def test_masked_by_baked_default_warns(caplog) -> None:
    """An explicit pin above the v17/v18 literals is masked even with no env pin above it."""
    with caplog.at_level(logging.WARNING):
        _settings(state_transition_v16_height=50000)
    hits = _masked_warnings(caplog)
    assert len(hits) == 1
    assert "V16_HEIGHT=50000" in hits[0]
    assert "V17_HEIGHT=8900" in hits[0] or "V18_HEIGHT=9600" in hits[0]


def test_default_only_config_is_quiet(caplog) -> None:
    """Baked historical defaults (v13/v14 superseded by v17/v18) never warn."""
    with caplog.at_level(logging.WARNING):
        _settings()
    assert _masked_warnings(caplog) == []


def test_env_masked_pin_warns(monkeypatch, caplog) -> None:
    monkeypatch.setenv("STATE_TRANSITION_V28_HEIGHT", "46125")
    monkeypatch.setenv("STATE_TRANSITION_V29_HEIGHT", "34868")
    with caplog.at_level(logging.WARNING):
        _settings()
    hits = _masked_warnings(caplog)
    assert len(hits) == 1
    assert "V28_HEIGHT=46125" in hits[0]


def test_unpinned_rungs_do_not_warn(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        _settings(state_transition_v29_height=34868)
    assert _masked_warnings(caplog) == []
