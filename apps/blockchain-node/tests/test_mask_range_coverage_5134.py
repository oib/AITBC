"""#5134 pins — AUDIT-BN-MASKED-PIN-RANGE-1.

The masked-pin startup warning examined ``range(3, 34)`` — rungs v34+ were
invisible to it, so the exact catastrophe shape the warning exists for
(v35 pinned at 69000, v39 mistakenly at 68500 → v35 dead, nobody told)
produced no warning at all. The cascade ceiling in
``get_block_version_for_height`` was the same hand-bumped magic number,
extended per rung while the warning was not — two copies of one fact,
drifting independently.

The fix derives the rung set from the ChainSettings fields themselves:
a new ``state_transition_vN_height`` field is automatically in range for
both the cascade and the warning — there is no ceiling left to bump.
"""

from __future__ import annotations

import logging


def _settings(**kwargs):
    from aitbc_chain.config import ChainSettings

    return ChainSettings(**kwargs)


def _masked_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "is masked by" in r.getMessage()]


class TestHighRungsAreExamined:
    """The audit's exact example, pre-fix invisible."""

    def test_v35_masked_by_v39_warns(self, caplog):
        """v35 at 69000 with v39 at 68500 — v35 can never be the active
        version. Pre-fix the warning never fired because 35 > 33."""
        with caplog.at_level(logging.WARNING):
            _settings(state_transition_v35_height=69000, state_transition_v39_height=68500)
        warnings = _masked_warnings(caplog)
        assert any("v35" in w or "V35" in w or "state_transition_v35" in w for w in warnings), (
            f"v35's masking must warn — got: {warnings}"
        )

    def test_v39_masked_by_v41_warns(self, caplog):
        """The boundary beyond the audit's example — every rung the model
        knows is examined, not just the ones someone remembered."""
        with caplog.at_level(logging.WARNING):
            _settings(state_transition_v39_height=69000, state_transition_v41_height=68000)
        assert _masked_warnings(caplog), "v39 masked by v41 must warn"

    def test_highest_rung_pair_warns(self, caplog):
        """The current top of the rung table: v42/v43 — nothing is above the
        warning's horizon anymore."""
        with caplog.at_level(logging.WARNING):
            _settings(state_transition_v42_height=69000, state_transition_v43_height=68000)
        assert _masked_warnings(caplog), "v42 masked by v43 must warn"

    def test_unmasked_high_rungs_stay_quiet(self, caplog):
        """Control: correctly ordered high pins produce no warning — the
        fleet's actual v35=v39=same-height shape is agreement, not masking."""
        with caplog.at_level(logging.WARNING):
            _settings(state_transition_v35_height=69000, state_transition_v39_height=69000)
        assert not _masked_warnings(caplog), f"equal heights are agreement — got: {_masked_warnings(caplog)}"


class TestDerivationCompleteness:
    def test_rung_versions_cover_every_model_field(self):
        """The structural guarantee: the derived rung set is exactly the set
        of state_transition_vN_height fields — a new field can never again
        land outside the examined range, because there is no range."""
        import re

        from aitbc_chain.config import ChainSettings, state_transition_rung_versions

        fields = {
            int(m.group(1))
            for name in ChainSettings.model_fields
            if (m := re.fullmatch(r"state_transition_v(\d+)_height", name))
        }
        derived = set(state_transition_rung_versions())
        assert derived == fields, f"derivation drifted: fields {sorted(fields)} vs derived {sorted(derived)}"
        assert max(derived) >= 43, "v43 exists — sanity that the scan sees real fields"

    def test_cascade_resolves_highest_known_rung(self, monkeypatch):
        """The cascade ceiling is the derived maximum, not a number someone
        typed: pinning only the highest field must resolve to it."""
        from aitbc_chain.state.state_transition_txmeta import get_block_version_for_height, settings

        for v in range(3, 44):
            monkeypatch.setattr(settings, f"state_transition_v{v}_height", None)
        monkeypatch.setattr(settings, "state_transition_v43_height", 100)
        assert get_block_version_for_height(100) == 43


class TestV2SemanticsPreserved:
    def test_v2_stays_out_of_the_mask_scan(self, caplog):
        """v2 inverts (heights BELOW its threshold run v1) — it was never in
        the scan and the derivation must not pull it in."""
        import re

        from aitbc_chain.config import ChainSettings

        # v2 is a real field — the derivation includes it (it IS a rung);
        # the mask scan's exclusion lives in the scan, not the derivation.
        fields = {
            int(m.group(1))
            for name in ChainSettings.model_fields
            if (m := re.fullmatch(r"state_transition_v(\d+)_height", name))
        }
        assert 2 in fields  # the field exists
        # the scan behavior: a v3 pin masked by nothing stays quiet even with v2 pinned low
        with caplog.at_level(logging.WARNING):
            _settings(state_transition_v2_height=1, state_transition_v3_height=1)
        assert not _masked_warnings(caplog)
