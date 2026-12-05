"""Tests for the SYNC_VALIDATE_SIGNATURES_SKIP_UNTIL production guard.

The kill-switch disables proposer-signature validation until a timestamp.
On production nodes a horizon beyond 48h is treated as an operator mistake
and fails closed instead of running indefinitely without validation.

#4071: honoring the skip additionally requires the explicit second flag
``SYNC_VALIDATE_SIGNATURES_ALLOW_SKIP`` — the same two-flag guard as the
wallet's ``WALLET_ALLOW_AUTH_DISABLED`` (#3305) — so one stray env line
cannot drop signature validation on its own.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

_ALLOW = "SYNC_VALIDATE_SIGNATURES_ALLOW_SKIP"


def _settings(skip_until: str):
    from aitbc_chain.config import ChainSettings

    return ChainSettings(sync_validate_signatures_skip_until=skip_until)


def test_skip_until_without_allow_flag_refused(monkeypatch) -> None:
    """#4071: a future skip-until alone must not disable validation — the node
    refuses to start until the operator confirms with the second flag."""
    monkeypatch.delenv(_ALLOW, raising=False)
    near = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    with pytest.raises(Exception, match="SYNC_VALIDATE_SIGNATURES_ALLOW_SKIP"):
        _settings(near)


def test_skip_until_with_allow_flag_disables_validation(monkeypatch) -> None:
    monkeypatch.setenv(_ALLOW, "1")
    near = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    s = _settings(near)
    assert s.sync_validate_signatures is False


def test_past_skip_until_needs_no_allow_flag(monkeypatch) -> None:
    """An expired skip-until never engages the kill-switch, so the second
    flag is not required for it."""
    monkeypatch.delenv(_ALLOW, raising=False)
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    s = _settings(past)
    assert s.sync_validate_signatures is True


def test_far_future_skip_refused_in_production(monkeypatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv(_ALLOW, "1")
    far = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    with pytest.raises(Exception, match="at most 48h"):
        _settings(far)


def test_short_skip_allowed_in_production(monkeypatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv(_ALLOW, "1")
    near = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    s = _settings(near)
    assert s.sync_validate_signatures is False


def test_far_future_skip_allowed_outside_production(monkeypatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv(_ALLOW, "1")
    far = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    s = _settings(far)
    assert s.sync_validate_signatures is False


def test_naive_timestamp_treated_as_utc(monkeypatch) -> None:
    """A naive ISO timestamp must not crash the validator (naive/aware TypeError)."""
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv(_ALLOW, "1")
    naive = (datetime.now(UTC) + timedelta(hours=1)).replace(tzinfo=None).isoformat()
    s = _settings(naive)
    assert s.sync_validate_signatures is False


def test_past_timestamp_leaves_validation_enabled() -> None:
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    s = _settings(past)
    assert s.sync_validate_signatures is True


def test_malformed_timestamp_leaves_validation_enabled() -> None:
    s = _settings("not-a-timestamp")
    assert s.sync_validate_signatures is True


def test_block_scoped_preregistered_defaults_true(monkeypatch) -> None:
    """CFG-1: a fresh or misconfigured node must never debit an account at
    RPC time, so the block-scoped path is the code default."""
    from aitbc_chain.config import ChainSettings

    monkeypatch.delenv("BLOCK_SCOPED_PREREGISTERED_TRANSACTIONS", raising=False)
    assert ChainSettings(_env_file=None).block_scoped_preregistered_transactions is True


def test_block_scoped_preregistered_env_false_refused(monkeypatch) -> None:
    """CFG-1 → #755 pin: an env `false` no longer overrides — it is refused
    at construction (non-block-scoped writes bypass apply on committed
    tables; the path survives only via post-construction patch in tests)."""
    from aitbc_chain.config import ChainSettings

    monkeypatch.setenv("BLOCK_SCOPED_PREREGISTERED_TRANSACTIONS", "false")
    with pytest.raises(Exception, match="block_scoped_preregistered_transactions"):
        ChainSettings(_env_file=None)
