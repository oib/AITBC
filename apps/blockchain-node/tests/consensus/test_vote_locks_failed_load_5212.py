"""#5212 — one failed read of consensus_state must not erase vote locks or penalties.

Pre-fix ``load_state`` wrapped the row read, the validator parse, the slashing
read and the safety-file restore in ONE try: any failure skipped the restore
entirely — the node took part with empty locks although pbft_safety.json was
intact, and the next save wrote the empty state over the good row (penalties
erased, switched-off validators back on). The audit reproduced two final
blocks at one height when two committers forgot at the same open height.

Wanted: the vote file is read independently of the row; a failed load refuses
to vote (the corrupt-file precedent) and is never saved over the stored row.
"""

from __future__ import annotations

import json
import sqlite3
import uuid

from sqlalchemy.exc import SQLAlchemyError

from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole

HASH_A = "0x" + "a" * 64
SEQ = 40000
V1 = "0x" + "11" * 20


def _chain_db(chain_id: str):
    from aitbc_chain.database import get_engine
    from aitbc_chain.metadata import chain_metadata

    from pathlib import Path

    Path(settings.get_db_path(chain_id)).parent.mkdir(parents=True, exist_ok=True)
    engine = get_engine(chain_id, create_ok=True)
    chain_metadata.create_all(engine)
    return engine


def _chain() -> str:
    return f"vl-5212-{uuid.uuid4().hex[:8]}"


def _make(chain_id: str) -> MultiValidatorPoA:
    _chain_db(chain_id)
    consensus = MultiValidatorPoA(chain_id, load_state=False)
    for i in range(4):
        addr = f"0x{i:040x}"
        consensus.add_validator(addr, 1000.0)
        consensus.validators[addr].role = ValidatorRole.PROPOSER
    consensus.validators[V1] = consensus.validators.get(V1) or consensus.validators[f"0x{0:040x}"]
    return consensus


def _seeded_chain() -> str:
    """A chain.db holding: a commit lock at an open height, 5 recorded offences,
    one switched-off validator, degraded reputation — the audit's exact setup."""
    chain_id = _chain()
    consensus = _make(chain_id)
    assert consensus.pbft_commit_lock_arm(SEQ, HASH_A) is True
    # recorded offences + a deactivated validator + degraded reputation
    mgr = consensus._slashing_manager
    for i in range(5):
        ev = mgr.detect_double_sign(V1, f"0x{i:064x}", f"0x{i + 10**6:064x}", 100 + i)
        assert ev is not None
        mgr.slashing_events.append(ev)
    victim = consensus.validators[f"0x{0:040x}"]
    victim.is_active = False
    victim.reputation = 0.4
    assert consensus.save_state() is True
    return chain_id


def _row(chain_id: str) -> dict:
    with sqlite3.connect(settings.get_db_path(chain_id)) as conn:
        row = conn.execute(
            "SELECT validator_set_json, slashing_events_json FROM consensus_state WHERE chain_id = ?",
            (chain_id,),
        ).fetchone()
    assert row is not None
    return {"validators": json.loads(row[0]), "events": json.loads(row[1])}


def _break_row_read(monkeypatch):
    """Every consensus_state read inside load_state raises — the audit's
    'one failed database read'."""
    import aitbc_chain.database as database

    class _Broken:
        def __enter__(self):
            raise SQLAlchemyError("disk I/O error")

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(database, "session_scope", lambda *a, **k: _Broken())


class TestFailedRowRead:
    def test_locks_are_restored_even_when_the_row_read_fails(self, monkeypatch):
        """The audit's core defect: the intact vote file is never opened."""
        chain_id = _seeded_chain()
        _break_row_read(monkeypatch)
        reborn = MultiValidatorPoA(chain_id, load_state=False)
        reborn.load_state()
        assert reborn.pbft_commit_lock_get(SEQ) == HASH_A, (
            "the intact pbft_safety.json must be read independently of the broken row"
        )

    def test_failed_load_refuses_new_votes(self, monkeypatch):
        chain_id = _seeded_chain()
        _break_row_read(monkeypatch)
        reborn = MultiValidatorPoA(chain_id, load_state=False)
        reborn.load_state()
        assert reborn.pbft_commit_lock_arm(SEQ + 1, HASH_A) is False, (
            "a node that could not read its state row must refuse to vote"
        )
        assert reborn.pbft_vc_floor_raise(SEQ + 1, 1) is False

    def test_failed_load_is_never_saved_over_the_row(self, monkeypatch):
        chain_id = _seeded_chain()
        before = _row(chain_id)
        _break_row_read(monkeypatch)
        reborn = MultiValidatorPoA(chain_id, load_state=False)
        reborn.load_state()
        # the failure is transient — one bad moment at start, then the disk is
        # fine again (the audit's exact shape). The degraded node must still
        # never write its half-empty state over the good row.
        monkeypatch.undo()
        reborn.save_state()
        after = _row(chain_id)
        assert len(after["events"]) == len(before["events"]) == 5, "penalties must not be erased"
        v0 = after["validators"][f"0x{0:040x}"]
        assert v0["is_active"] is False, "the switched-off validator must stay off"
        assert v0["reputation"] == 0.4

    def test_metric_and_error_log_mark_the_failure(self, monkeypatch, caplog):
        chain_id = _seeded_chain()
        _break_row_read(monkeypatch)
        reborn = MultiValidatorPoA(chain_id, load_state=False)
        with caplog.at_level("ERROR"):
            reborn.load_state()
        assert any("Failed to load consensus state" in r.message for r in caplog.records), (
            "the alertable log line must still fire"
        )


class TestUnreadableColumn:
    def test_slashing_column_failure_keeps_locks_and_refuses(self, monkeypatch):
        """The mid-try failure: the row itself reads fine, the slashing blob
        length query dies — pre-fix this skipped the safety restore too."""
        chain_id = _seeded_chain()
        # sqlite >= 3.35: drop the column so the length query fails while the
        # row read itself still works.
        with sqlite3.connect(settings.get_db_path(chain_id)) as conn:
            conn.execute("ALTER TABLE consensus_state DROP COLUMN slashing_events_json")
        reborn = MultiValidatorPoA(chain_id, load_state=False)
        reborn.load_state()
        assert reborn.pbft_commit_lock_get(SEQ) == HASH_A, "a dead slashing column must not cost the vote locks"
        assert reborn.pbft_commit_lock_arm(SEQ + 1, HASH_A) is False


class TestControlsUnaffected:
    def test_clean_start_restores_locks_and_allows_votes(self):
        chain_id = _seeded_chain()
        reborn = MultiValidatorPoA(chain_id)
        assert reborn.pbft_commit_lock_get(SEQ) == HASH_A
        assert reborn.pbft_commit_lock_arm(SEQ + 1, HASH_A) is True

    def test_missing_row_first_start_is_not_degraded(self):
        chain_id = _chain()
        _chain_db(chain_id)
        # no consensus_state row at all — the legitimate first start
        monkeypatched = MultiValidatorPoA(chain_id, load_state=False)
        monkeypatched.load_state()
        assert monkeypatched.pbft_commit_lock_arm(SEQ, HASH_A) is True, (
            "a first start with no row must not be treated as a failure"
        )

    def test_successful_reload_clears_the_refusal(self, monkeypatch):
        chain_id = _seeded_chain()
        _break_row_read(monkeypatch)
        reborn = MultiValidatorPoA(chain_id, load_state=False)
        reborn.load_state()
        assert reborn.pbft_commit_lock_arm(SEQ + 1, HASH_A) is False
        monkeypatch.undo()
        assert reborn.load_state() is True, "a later clean read must restore participation"
        assert reborn.pbft_commit_lock_arm(SEQ + 1, HASH_A) is True
