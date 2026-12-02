"""#3814 — PBFT local vote markers must be pruned with the message buckets.

``_local_prepared``/``_local_committed`` gain one ``"{seq}:{view}"`` key per
local prepare/commit, but ``_cleanup_messages`` pruned every other
per-height table and never these two sets — an unbounded leak linear in
chain height (~200-300 B/height across both sets). The markers exist only
to suppress duplicate votes for in-flight heights; for executed heights
their absence is already the post-restart state the network tolerates.
"""

from __future__ import annotations

from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.consensus.pbft import PBFTConsensus


def _pbft() -> PBFTConsensus:
    consensus = MultiValidatorPoA("test-localsets")
    for i in range(4):
        addr = f"0x{i:040x}"
        consensus.add_validator(addr, 1000.0)
        consensus.validators[addr].role = ValidatorRole.PROPOSER
    return PBFTConsensus(consensus, private_key="", chain_id="test-localsets", local_validator="0x0")


def test_cleanup_prunes_local_vote_markers_below_sequence() -> None:
    pbft = _pbft()
    # Simulate several executed heights plus in-flight votes at the current one.
    for seq in (5, 6, 7):
        pbft._local_prepared.add(f"{seq}:0")
        pbft._local_committed.add(f"{seq}:0")
    pbft._local_prepared.add("8:0")
    pbft._local_prepared.add("8:3")  # view rotation at the in-flight height
    pbft._local_committed.add("8:0")

    pbft._cleanup_messages(8)

    assert "5:0" not in pbft._local_prepared
    assert "6:0" not in pbft._local_prepared
    assert "7:0" not in pbft._local_prepared
    assert "5:0" not in pbft._local_committed
    assert "7:0" not in pbft._local_committed
    # In-flight height markers survive — the dedupe they provide is live.
    assert "8:0" in pbft._local_prepared
    assert "8:3" in pbft._local_prepared
    assert "8:0" in pbft._local_committed


def test_cleanup_preserves_future_view_markers_at_current_sequence() -> None:
    """A stalled height climbing views keeps every marker at that height —
    only strictly-older sequences are pruned."""
    pbft = _pbft()
    pbft._local_prepared.add("9:0")
    pbft._local_prepared.add("10:7")
    pbft._local_committed.add("10:7")

    pbft._cleanup_messages(10)

    assert "9:0" not in pbft._local_prepared
    assert "10:7" in pbft._local_prepared
    assert "10:7" in pbft._local_committed


def test_sync_to_head_prunes_markers() -> None:
    """sync_to_head routes through _cleanup_messages — restart-rejoin must
    drop the same markers rather than carrying pre-crash height state."""
    pbft = _pbft()
    pbft._local_prepared.add("3:0")
    pbft._local_committed.add("3:0")
    pbft._local_prepared.add("12:1")

    assert pbft.sync_to_head(12) is True

    assert "3:0" not in pbft._local_prepared
    assert "3:0" not in pbft._local_committed
    assert "12:1" in pbft._local_prepared
