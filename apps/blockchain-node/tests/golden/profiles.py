"""Gate-pin profiles the golden corpus is recorded and checked under.

``deployed`` pins every gate attribute to the value the live fleet runs today
(``/etc/aitbc/blockchain.env`` on the fleet: ``STATE_TRANSITION_V2_HEIGHT=0``,
``V3=5470``, ``V11=35400``, ``V12=37500``, ``BRIDGE_LOCK_LEAF_V2_HEIGHT=51000``;
every other gate takes its ``config.py`` default, which is what the chain ran).

``gates0`` sets every gate height to 0 — the pre-correction ``bc-2`` reading.
On unmodified code this is *not* "all rules on from genesis":
``get_block_version`` treats a falsy threshold as unset, so the height cascade
returns **1** at every height for an unstamped block (the proposer-side
``get_block_version_for_height`` would return 2), the v8 stamp-vs-height fork
never activates (its ``> 0`` gate fails), and a recorded
``state_transition_version`` stamp is therefore honoured at *every* height.
``bridge_lock_leaf_v2_height`` and ``escrow_fee_sweep_pass_min_height`` have
the opposite convention — a ``>=`` compare against the pin, so 0 activates
them from the first block. Kept unchanged: it documents the trap.

``gates1`` sets every gate height to 1 — the corrected ``bc-2`` reading.
Every falsy-skip threshold fires from block 1 (``height >= 1``), the ``>=``
gates activate on the same boundary, and the producer stamps the newest
armed ``state_transition_version`` into every block it builds from height 1
on (21 on the AGENT-SPEND-B-1 build).
Block 0 is the sole exception on both paths: replay honours its recorded
stamp (v8 advisory mode needs ``height >= v8_threshold``, so h0 stays in the
stamp-wins branch) and the producer stamps 1 into it — genesis carries no
transactions, so v1 there is structural, not a rule bypass. The corpus records
exactly what the code does under each profile; any bc-2 release that
collapses the gates in code must still match ``deployed`` on this corpus.
"""

from __future__ import annotations

# Every apply-relevant gate attribute on aitbc_chain.config.settings, in one
# place so a corpus run cannot silently pick up a code-default drift or a
# leaked deployment env file.
GATE_ATTRS: tuple[str, ...] = (
    "state_transition_v2_height",
    "state_transition_v3_height",
    "state_transition_v4_height",
    "state_transition_v5_height",
    "state_transition_v6_height",
    "state_transition_v7_height",
    "state_transition_v8_height",
    "state_transition_v9_height",
    "state_transition_v10_height",
    "state_transition_v11_height",
    "state_transition_v12_height",
    "state_transition_v13_height",
    "state_transition_v14_height",
    "state_transition_v15_height",
    "state_transition_v16_height",
    "state_transition_v17_height",
    "state_transition_v18_height",
    "state_transition_v19_height",
    "state_transition_v20_height",
    "state_transition_v21_height",
    "state_transition_v22_height",
    "state_transition_v23_height",
    "state_transition_v24_height",
    "state_transition_v25_height",
    "state_transition_v26_height",
    "state_transition_v27_height",
    "state_transition_v28_height",
    "state_transition_v29_height",
    "state_transition_v30_height",
    "state_transition_v31_height",
    "state_transition_v32_height",
    "state_transition_v33_height",
    "state_transition_v34_height",
    "state_transition_v37_height",
    "state_transition_v35_height",
    "state_transition_v36_height",
    "state_transition_v38_height",
    "state_transition_v39_height",
    "state_transition_v40_height",
    "state_transition_v41_height",
    "state_transition_v42_height",
    "state_transition_v45_height",
    "state_transition_v43_height",
    "state_transition_v44_height",
    "state_transition_v46_height",
    "state_transition_v47_height",
    "state_transition_v48_height",
    "state_transition_v49_height",
    "state_transition_v50_height",
    "state_transition_v51_height",
    "state_transition_v52_height",
    "state_transition_v53_height",
    "state_transition_v54_height",
    "state_transition_v55_height",
    "bridge_lock_leaf_v2_height",
    "escrow_fee_sweep_pass_min_height",
)

DEPLOYED_PINS: dict[str, int] = {
    "state_transition_v2_height": 0,
    "state_transition_v3_height": 5470,
    "state_transition_v4_height": 11000,
    "state_transition_v5_height": 24000,
    "state_transition_v6_height": 0,
    "state_transition_v7_height": 24650,
    "state_transition_v8_height": 24800,
    "state_transition_v9_height": 30400,
    "state_transition_v10_height": 32100,
    "state_transition_v11_height": 35400,
    "state_transition_v12_height": 37500,
    "state_transition_v13_height": 46100,
    "state_transition_v14_height": 46100,
    "state_transition_v15_height": 0,
    "state_transition_v16_height": 0,
    "state_transition_v17_height": 0,
    "state_transition_v18_height": 9600,
    "state_transition_v19_height": 0,
    "state_transition_v20_height": 18200,
    "state_transition_v21_height": 0,
    "state_transition_v22_height": 0,
    "state_transition_v23_height": 0,
    "state_transition_v24_height": 0,
    "state_transition_v25_height": 0,
    "state_transition_v26_height": 0,
    "state_transition_v27_height": 0,
    "state_transition_v28_height": 0,
    "state_transition_v29_height": 0,
    "state_transition_v30_height": 0,
    "state_transition_v31_height": 0,
    "state_transition_v32_height": 0,
    "state_transition_v33_height": 0,
    "state_transition_v34_height": 0,
    "state_transition_v37_height": 0,
    "state_transition_v35_height": 0,
    "state_transition_v36_height": 0,
    "state_transition_v38_height": 0,
    "state_transition_v39_height": 0,
    "state_transition_v40_height": 0,
    "state_transition_v41_height": 0,
    "state_transition_v42_height": 0,
    "state_transition_v45_height": 0,
    "state_transition_v43_height": 0,
    "state_transition_v44_height": 0,
    "state_transition_v46_height": 0,
    # #5038: dormant on the historical fleet the corpus records — the rung
    # did not exist in the recorded era.
    "state_transition_v47_height": 0,
    # #5252: dormant for the same reason — the rung did not exist in the
    # recorded era; activation is a separate operator pin.
    "state_transition_v48_height": 0,
    # #5249: dormant for the same reason — the rung did not exist in the
    # recorded era; activation is a separate operator pin.
    "state_transition_v49_height": 0,
    # #5250: dormant for the same reason — the rung did not exist in the
    # recorded era; activation is a separate operator pin.
    "state_transition_v50_height": 0,
    "state_transition_v51_height": 0,
    "state_transition_v52_height": 0,
    "state_transition_v53_height": 0,
    "state_transition_v54_height": 0,
    "state_transition_v55_height": 0,
    "bridge_lock_leaf_v2_height": 51000,
    "escrow_fee_sweep_pass_min_height": 35400,
}

GATES0_PINS: dict[str, int] = dict.fromkeys(GATE_ATTRS, 0)
GATES1_PINS: dict[str, int] = dict.fromkeys(GATE_ATTRS, 1)

PROFILES: dict[str, dict[str, int]] = {
    "deployed": DEPLOYED_PINS,
    "gates0": GATES0_PINS,
    "gates1": GATES1_PINS,
}


def apply_profile(settings_obj: object, name: str) -> dict[str, int]:
    """Pin every gate attribute on ``settings_obj`` to the profile's value."""
    pins = PROFILES[name]
    for attr in GATE_ATTRS:
        setattr(settings_obj, attr, pins[attr])
    return dict(pins)
