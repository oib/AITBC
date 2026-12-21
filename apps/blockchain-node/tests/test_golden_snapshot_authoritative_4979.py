"""#4979 — the golden engine's per-tx ``accounts`` snapshot must report
committed-in-transaction state, not the ORM identity-map view.

Apply's balance/nonce writes are raw ``UPDATE account`` statements that
bypass the ORM, so a ``session.get``-loaded ``Account`` can keep pre-apply
attributes. Whether that stale object survives until the snapshot read is
GC-timing-dependent (weak identity map): the first replay in a process
reported ``10000/0`` while later replays reported the committed ``9899/1``
for the same case — the drift this row audited. ``_account_snapshot`` now
reads through ``read_current_account`` (raw SQL), the same authoritative
source ``compute_state_root_full`` uses, making the recorded view
deterministic under every gate profile.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Same path shim as test_golden_vectors.py: the app's tests/ dir must precede
# the repo root's ``tests`` package on sys.path for the golden package import.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from golden import engine  # noqa: E402

from sqlalchemy import text  # noqa: E402
from sqlmodel import Session  # noqa: E402

from aitbc_chain.base_models import Account  # noqa: E402

_CHAIN_ID = "test-chain"
_ADDR = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"


def test_account_snapshot_reads_committed_state_not_identity_map():
    engine.reset_chain(_CHAIN_ID)
    session = engine.open_session(_CHAIN_ID)
    try:
        engine.seed_rows(
            session,
            "account",
            [
                {
                    "chain_id": _CHAIN_ID,
                    "address": _ADDR,
                    "balance": 10000,
                    "nonce": 0,
                }
            ],
        )
        session.commit()

        # Populate the identity map, then move the row behind its back —
        # exactly what apply's raw ``UPDATE account`` writes do.
        acct = session.get(Account, (_CHAIN_ID, _ADDR))
        assert acct is not None and acct.balance == 10000 and acct.nonce == 0
        session.execute(
            text("UPDATE account SET balance = 9899, nonce = 1 WHERE chain_id = :chain_id AND address = :address"),
            {"chain_id": _CHAIN_ID, "address": _ADDR},
        )

        snap = engine._account_snapshot(session, _CHAIN_ID, {_ADDR})
        assert snap[_ADDR] == {"balance": 9899, "nonce": 1}
        # The mapped object is still stale — the snapshot must not depend on it.
        assert acct.balance == 10000 and acct.nonce == 0
    finally:
        session.close()


def test_account_snapshot_reports_absent_for_missing_rows():
    engine.reset_chain(_CHAIN_ID)
    session: Session = engine.open_session(_CHAIN_ID)
    try:
        snap = engine._account_snapshot(session, _CHAIN_ID, {_ADDR, "0x" + "00" * 20})
        assert snap[_ADDR] == "absent"
        assert snap["0x" + "00" * 20] == "absent"
    finally:
        session.close()
