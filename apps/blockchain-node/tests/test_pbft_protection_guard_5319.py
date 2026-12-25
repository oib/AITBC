"""#5319 AUDIT-CONS-PBFT-WITHOUT-VIEWCHANGE-SILENT-1 — startup guard pins.

The audit: voting can be switched on (``PBFT_CONSENSUS_ENABLED=true``)
without the rules that protect a finished vote (``PBFT_VIEW_CHANGE_HEIGHT``,
``PBFT_LOCKED_CROSS_AUTHOR_HEIGHT``) — both unset by default — and the node
starts without a warning. Two different blocks at one height can then each
collect a full vote: a slow disk freezing the author right after the vote
is enough, no attacker needed. The finished block can even be stored and
then removed again — a payment in it would have shown as done first and
disappeared.

Done-when 1: a node with voting on and no view-change height says so
clearly at start-up (errors refuse in production exactly like the #1722 UC
guard; warnings always log). Replay of existing history is unaffected —
the guard reads settings only.

Pins:
  p1  defaults are clean (pbft off — no findings)
  p2  pbft on + no view-change height -> error finding (RED pre-fix: no finding at all)
  p3  pbft on + view-change armed -> no error
  p4  pbft on + view-change armed + locked-cross-author missing -> warning, not error
  p5  both heights armed -> completely clean
  p6  production refuses to start on the error combination
  p7  non-production warns and starts on the error combination
  p8  multi-validator on but pbft OFF -> clean (no voting, no hole)
  p9  the error message names the remediation (set the height, fleet-uniform)
"""

from __future__ import annotations

import logging

import pytest
from aitbc_chain.config import ChainSettings


def _findings(cfg):
    from aitbc_chain.config_consensus import pbft_protection_findings

    return pbft_protection_findings(cfg)


def test_p1_defaults_are_clean():
    assert _findings(ChainSettings()) == ([], [])


def test_p2_pbft_without_viewchange_is_an_error():
    errors, _warnings = _findings(ChainSettings(pbft_consensus_enabled=True))
    assert len(errors) == 1
    assert "pbft_view_change_height" in errors[0]


def test_p3_viewchange_armed_clears_the_error():
    errors, _warnings = _findings(
        ChainSettings(pbft_consensus_enabled=True, pbft_view_change_height=100, pbft_locked_cross_author_height=100)
    )
    assert errors == []


def test_p4_locked_cross_author_missing_is_a_warning_not_error():
    errors, warnings = _findings(ChainSettings(pbft_consensus_enabled=True, pbft_view_change_height=100))
    assert errors == [], (
        "the fleet itself ran VC-armed/locked-cross-unarmed mid-rollout — that shape is a warning, not a startup refusal"
    )
    assert len(warnings) == 1
    assert "pbft_locked_cross_author_height" in warnings[0]


def test_p5_both_armed_is_completely_clean():
    assert _findings(
        ChainSettings(pbft_consensus_enabled=True, pbft_view_change_height=100, pbft_locked_cross_author_height=100)
    ) == ([], [])


def test_p6_production_refuses_to_start(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(ValueError, match="pbft"):
        ChainSettings(pbft_consensus_enabled=True)


def test_p7_non_production_warns_and_starts(monkeypatch, caplog):
    monkeypatch.setenv("ENVIRONMENT", "development")
    with caplog.at_level(logging.WARNING):
        cfg = ChainSettings(pbft_consensus_enabled=True)
    assert cfg.pbft_consensus_enabled is True
    # discriminate against the warning-class message: the dev-startup finding must be
    # the error-class one — the missing view-change height, not the milder
    # locked-cross-author warning (the battery caught the loose version passing on it).
    assert any(
        "without pbft_view_change_height" in r.getMessage() and "finished vote" in r.getMessage() for r in caplog.records
    )


def test_p8_multi_validator_without_pbft_is_clean():
    assert _findings(ChainSettings(multi_validator_consensus_enabled=True)) == ([], [])


def test_p9_error_message_names_the_remediation():
    errors, _ = _findings(ChainSettings(pbft_consensus_enabled=True))
    assert "PBFT_VIEW_CHANGE_HEIGHT" in errors[0]
    assert "all validators" in errors[0]
