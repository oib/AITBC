"""#5309 (AUDIT-BN-VALIDATOR-REMOVAL-UNHASHED-1) — the validator_deactivation
table joins the committed side-table hash at v55.

The table already sat in CONSENSUS_STATE_TABLES (the fleet digest comparison
would report drift) but in NO block-carried state hash: nodes could disagree
about a validator removal with no block ever refused, and once chain
slashing arms the divergent sets produce divergent consensus. The v55 rung
adds the table to the committed set exactly on the v46 template — the table
is written only inside apply as a pure function of the sealed marker tx, so
the aux check stays verifiable, and it is empty fleet-wide at registration,
so a rung pinned before the first marker transitions the hash cleanly.

Pins:
- p1 version resolution: v55 includes the table, v54/v46/None do not — the
  historical eras stay byte-identical (pre-fix red: no v55 branch exists);
- p2 the earlier sets are frozen — v46 membership unchanged, and the table
  appears in the v55 set exactly once;
- p3 the table's digest projection is non-empty and carries the consensus
  columns (mirrors the #5256 projection invariant);
- p4 apply-only-writer ratchet: the only construction of the row outside
  tests is the marker apply handler — an RPC writer appearing later must
  trip here before it silently breaks aux-check verifiability.
"""

from __future__ import annotations

import re
from pathlib import Path

# aitbc_chain.database import registers every model on the metadata
import aitbc_chain.database  # noqa: F401
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.block_deltas import DIGEST_COLUMN_ALLOWLIST, VOLATILE_DIGEST_COLUMNS
from aitbc_chain.state.side_root_shadow import (
    COMMITTED_TABLES_V46,
    COMMITTED_TABLES_V55,
    committed_tables_for_version,
)


def test_p1_version_resolution():
    assert "validator_deactivation" in committed_tables_for_version(55)
    assert "validator_deactivation" in committed_tables_for_version(56)  # future versions inherit
    for v in (54, 46, 21, 18, 15, None):
        assert "validator_deactivation" not in committed_tables_for_version(v), (
            f"era {v} must stay byte-identical — historical digests are sealed truth"
        )


def test_p2_earlier_sets_frozen_and_exactly_once():
    assert "agent_spend_activation" in COMMITTED_TABLES_V46
    assert "validator_deactivation" not in COMMITTED_TABLES_V46
    assert list(COMMITTED_TABLES_V55).count("validator_deactivation") == 1
    # v55 is exactly v46 plus the one table — nothing else crept in or dropped out
    assert set(COMMITTED_TABLES_V55) == set(COMMITTED_TABLES_V46) | {"validator_deactivation"}


def test_p3_digest_projection_non_empty():
    table = chain_metadata.tables["validator_deactivation"]
    cols = {c.name for c in table.columns}
    keep = cols - set(VOLATILE_DIGEST_COLUMNS)
    allow = DIGEST_COLUMN_ALLOWLIST.get("validator_deactivation")
    if allow is not None:
        keep &= set(allow)
    assert keep, "volatile columns consumed the whole table — the hash would always match"
    assert {"validator_address", "block_height"} <= keep, (
        "the removal's consensus content — WHO is out and SINCE WHEN — must shape the hash"
    )


def test_p4_apply_only_writer_ratchet():
    """The aux check is verifiable only while every row is a pure function of
    the sealed tx. Grep the source tree: constructions of the row outside
    tests must be exactly the one in the apply handler."""
    src_root = Path(__file__).resolve().parents[1] / "src" / "aitbc_chain"
    writers = []
    for py in src_root.rglob("*.py"):
        for i, line in enumerate(py.read_text().splitlines(), 1):
            if re.search(r"^\s*ValidatorDeactivation\(", line):
                writers.append(f"{py.relative_to(src_root)}:{i}")
    assert writers == ["state/state_transition_handlers.py:702"], (
        f"validator_deactivation gained writers outside the apply handler: {writers} — "
        "a non-apply writer makes the committed hash unverifiable (the volatile-table trap)"
    )
