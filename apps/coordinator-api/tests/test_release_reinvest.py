"""#4534: auto_reinvest_pct is rejected loudly — chain-side AUTO_STAKE emission
was retired (v9) and the type is consensus-unsealable, so accepting the pct
would promise a reinvestment that never happens."""

from __future__ import annotations

import pytest

from coordinator_api.custom_types import Constraints


def test_constraints_reject_auto_reinvest_pct() -> None:
    with pytest.raises(ValueError, match="auto_reinvest_pct is not supported"):
        Constraints(auto_reinvest_pct=30)


def test_constraints_from_record_strips_legacy_pct() -> None:
    cleaned = Constraints.from_record({"auto_reinvest_pct": 30, "models": ["m"]})
    assert cleaned.models == ["m"]


def test_constraints_without_pct_pass() -> None:
    assert Constraints(max_price=1).max_price == 1
