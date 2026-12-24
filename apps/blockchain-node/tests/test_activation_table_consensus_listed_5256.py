"""AUDIT-BN-ACTIVATION-TABLE-NOT-COMPARED-1 (#5256) — the v46
``agent_spend_activation`` table decides whether a spending session is
active, so it decides whether a transaction is valid: consensus state. It was
missing from ``CONSENSUS_STATE_TABLES``, so the fleet digest comparison —
built from that list — would stay green even if the rows diverged between
nodes; the first symptom would be a block one node refuses and the others
accept.

The fix lists the table (it already sat in ``COMMITTED_TABLES_V46`` — the
fingerprint machinery knew what the digest list did not) and restores the
coverage check the repo split removed: every table in the chain metadata
must be in exactly one of the two lists, so the next table can never go
unclassified again. The embedded-spec parity half of the removed test cannot
live here — the spec generator and the fallback copy moved to `aitbc-ops` in
the split (`adf0c64603`) — the fallback update rides with this row's
aitbc-ops companion commit instead.
"""

from __future__ import annotations

# aitbc_chain.database import registers every model on the metadata
import aitbc_chain.database  # noqa: F401
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.block_deltas import (
    AUX_SHIPPED_TABLES,
    CONSENSUS_STATE_TABLES,
    DIGEST_COLUMN_ALLOWLIST,
    SERVICE_STATE_TABLES,
    VOLATILE_DIGEST_COLUMNS,
)


def test_p1_activation_table_is_consensus_listed():
    """done-when 1 first half: the table is in the consensus list — it decides
    transaction validity, so nodes must provably hold identical rows."""
    assert "agent_spend_activation" in CONSENSUS_STATE_TABLES
    assert "agent_spend_activation" not in SERVICE_STATE_TABLES


def test_p2_every_table_is_classified_exactly_once():
    """The restored check (the audit's done-when 2): every table in the chain
    metadata belongs to exactly one of the two lists. Pre-fix this pin fails
    on exactly `agent_spend_activation` — the audit's reproduction of the
    hole, now impossible for any future table."""
    all_tables = set(chain_metadata.tables)
    classified = set(CONSENSUS_STATE_TABLES) | set(SERVICE_STATE_TABLES)
    unclassified = all_tables - classified
    assert not unclassified, f"unclassified tables: {sorted(unclassified)}"
    absent = classified - all_tables
    assert not absent, f"classified but absent from metadata: {sorted(absent)}"
    overlap = set(CONSENSUS_STATE_TABLES) & set(SERVICE_STATE_TABLES)
    assert not overlap, f"in both lists: {sorted(overlap)}"


def test_p3_activation_table_digest_projection_non_empty():
    """The table must contribute real columns to the digest — a consensus
    table whose volatile set consumed every column would hash an empty
    projection and always match, re-creating the blindness inside the list."""
    table = chain_metadata.tables["agent_spend_activation"]
    cols = {c.name for c in table.columns}
    keep = cols - set(VOLATILE_DIGEST_COLUMNS)
    allow = DIGEST_COLUMN_ALLOWLIST.get("agent_spend_activation")
    if allow is not None:
        keep &= set(allow)
    assert keep, "volatile columns consumed the whole table — the digest would always match"
    # the table's semantics: session identity and activation height are the consensus content
    assert {"session_id", "activated_height"} <= keep


def test_p4_consensus_tables_all_keep_semantic_columns():
    """The same projection check across every consensus table — the second
    self-contained invariant from the removed suite, restored with it."""
    for name in sorted(set(CONSENSUS_STATE_TABLES) | set(AUX_SHIPPED_TABLES)):
        table = chain_metadata.tables[name]
        cols = {c.name for c in table.columns}
        allow = DIGEST_COLUMN_ALLOWLIST.get(name)
        keep = cols - set(VOLATILE_DIGEST_COLUMNS)
        if allow is not None:
            keep &= set(allow)
        assert keep, f"{name}: volatile columns consumed the whole table"
