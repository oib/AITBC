"""#5246 pins — AUDIT-BC-V46-PIN-ENABLES-V44-1, done-when item 3.

Block 69650 pinned v45/v46 while v43/v44 were never set: cumulative pins
meant the chain jumped v42 → v46 and the v43/v44 rules went live with no
decision of their own — nobody was warned, because the startup validation
(#5134) only covers pins that are set-and-masked, not lower rungs missing
entirely. The auditor's direction: setting a height while a lower version
is unset must warn at start, naming the unset rungs and the consequence.

Warn-only, never refuse — restarts on hosts carrying the configuration
must not break (same rationale as #5134).
"""

from __future__ import annotations

import logging


def _settings(**kwargs):
    from aitbc_chain.config import ChainSettings

    return ChainSettings(**kwargs)


def _implicit_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "activate implicitly" in r.getMessage()]


def _masked_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "is masked by" in r.getMessage()]


class TestHigherSetLowerUnsetWarns:
    """The incident shape, verbatim: v46 pinned, v43/v44 unset."""

    def test_p1_incident_shape_warns_for_each_unset_lower_rung(self, caplog):
        with caplog.at_level(logging.WARNING):
            _settings(state_transition_v46_height=69650)
        warnings = _implicit_warnings(caplog)
        for rung in (43, 44):
            assert any(f"state_transition_v{rung}_height" in w.lower() or f"v{rung}" in w.lower() for w in warnings), (
                f"v{rung} unset under a v46 pin must warn — got: {warnings}"
            )

    def test_p2_warning_names_consequence_and_height(self, caplog):
        """The exact content the director asked for: the warning names the
        unset rung and states plainly that its semantics activate implicitly
        at the higher rung's height."""
        with caplog.at_level(logging.WARNING):
            _settings(state_transition_v46_height=69650)
        warnings = [w for w in _implicit_warnings(caplog) if "v44" in w.lower()]
        assert warnings, "v44 must warn"
        w = warnings[0]
        assert "69650" in w, f"the activating height must be named — got: {w}"
        assert "implicitly" in w, f"the consequence must be stated plainly — got: {w}"

    def test_p3_warn_only_never_refuses(self, caplog):
        """Restarts must not break: the settings construct fine and carry
        the pinned value."""
        with caplog.at_level(logging.WARNING):
            s = _settings(state_transition_v46_height=69650)
        assert s.state_transition_v46_height == 69650


class TestAllSetStaysQuiet:
    def test_p4_contiguous_pins_no_warning(self, caplog):
        """Every unsettable rung pinned — nothing is implicit. "All-set"
        means the whole frontier without baked cover: v19 upward (v19+ have
        no baked live rung anywhere above them). v3/v6/v15/v16 stay silent
        WITHOUT pins — they are baked-covered, pinned or not."""
        pins = {f"state_transition_v{v}_height": 60000 + v for v in range(19, 47)}
        with caplog.at_level(logging.WARNING):
            _settings(**pins)
        assert not _implicit_warnings(caplog), f"all-set must not warn — got: {_implicit_warnings(caplog)}"

    def test_p4b_sparse_frontier_is_the_warning_case(self, caplog):
        """The contrast: pinning only the incident rungs leaves the v19-v42
        frontier implicit — and the warning is RIGHT to say so. Sparse
        pinning is a decision the operator should have to see, not noise:
        it is exactly how the 69650 arming happened."""
        with caplog.at_level(logging.WARNING):
            _settings(
                state_transition_v43_height=69000,
                state_transition_v44_height=69200,
                state_transition_v45_height=69650,
                state_transition_v46_height=69650,
            )
        warnings = _implicit_warnings(caplog)
        assert any("v19" in w.lower() for w in warnings), "the sparse frontier must surface — the warning is correct here"


class TestMaskedWarningIndependent:
    def test_p5_masked_pin_warning_still_fires(self, caplog):
        """The #5134 warning is a separate defect class: a pin that is set
        but dead must still complain, independently of the new check."""
        with caplog.at_level(logging.WARNING):
            _settings(state_transition_v42_height=69000, state_transition_v43_height=68000)
        assert _masked_warnings(caplog), "v42 masked by v43 must still warn via #5134"

    def test_p6_both_classes_fire_together(self, caplog):
        """v44 pinned below v46 is masked (#5134 class) AND v43 unset is
        implicit (#5246 class) — one start, both warnings."""
        with caplog.at_level(logging.WARNING):
            # v44 pinned ABOVE v46: dead before it starts — the #5134 masked
            # class. (v44 below v46 would just be live for the gap, no masking.)
            _settings(state_transition_v44_height=69700, state_transition_v46_height=69650)
        assert _masked_warnings(caplog), "the masked class must fire"
        implicit = [w for w in _implicit_warnings(caplog) if "v43" in w.lower()]
        assert implicit, "the implicit class must fire alongside"


class TestBakedHistoryStaysQuiet:
    def test_p7_default_settings_no_warning(self, caplog):
        """No explicit pins at all — the baked historical table activates
        nothing implicitly that anyone decided by hand."""
        with caplog.at_level(logging.WARNING):
            _settings()
        assert not _implicit_warnings(caplog), f"baked defaults must not warn — got: {_implicit_warnings(caplog)}"

    def test_p8_baked_covered_unset_rungs_no_warning(self, caplog):
        """The v13/v14-vs-v17/v18 logic class: v15/v16 have no heights, but
        their implicit activation at v17's baked 8900 is genesis design, not
        an operator decision — an explicit pin below the None-rung frontier
        must not re-report baked history. Same for v3/v6 (baked 0, covered
        by baked v4/v5/v7)."""
        with caplog.at_level(logging.WARNING):
            _settings(state_transition_v18_height=9600)
        assert not _implicit_warnings(caplog), f"baked-covered unset rungs must not warn — got: {_implicit_warnings(caplog)}"

    def test_p9_unset_rung_without_baked_cover_does_warn(self, caplog):
        """The contrast that proves the exclusion is precise, not a gag:
        v19+ carry no baked cover anywhere above them, so an explicit pin
        over an unset v19+ rung IS an operator decision and must warn."""
        with caplog.at_level(logging.WARNING):
            _settings(state_transition_v20_height=50000)
        warnings = [w for w in _implicit_warnings(caplog) if "v19" in w.lower()]
        assert warnings, "v19 unset under an explicit v20 pin must warn"
