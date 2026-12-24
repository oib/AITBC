"""
B14: Integration tests for consensus (full rounds, slashing, view change, persistence)
"""

from decimal import Decimal
from unittest.mock import Mock

import pytest

from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole


def _make_consensus(n_validators: int = 4, chain_id: str = "test-int-chain") -> MultiValidatorPoA:
    """Create a MultiValidatorPoA with n validators, all PROPOSER role.

    ``load_state=False``: these tests drive state explicitly through mocked
    sessions and never materialize a chain.db. Post-#5212 a constructor load
    that cannot read the row (here: chain db absent) arms the refuse-to-vote
    / refuse-to-save degradation, which is correct in production — the node's
    init_db always precedes consensus — but is not what this file exercises.
    """
    consensus = MultiValidatorPoA(chain_id, load_state=False)
    for i in range(n_validators):
        addr = f"0x{i:040x}"
        consensus.add_validator(addr, 1000.0)
        consensus.validators[addr].role = ValidatorRole.PROPOSER
    return consensus


class _LoadQuery:
    """Query stand-in for ``load_state``: #2143 defers the history column and
    reads it (and its length) through separate column queries."""

    def __init__(self, row):
        self.row = row

    def filter_by(self, **kwargs):
        return self

    def options(self, *args):
        return self

    def filter(self, *args):
        return self

    def scalar(self):
        return self.row.slashing_events_json

    def first(self):
        return self.row


def test_state_persistence_save_load():
    """save_state then load_state restores validators (mock the DB session)"""
    consensus = _make_consensus(3, chain_id="test-persist-chain")
    # The mock session simulates a DB row
    mock_row = Mock()
    mock_row.current_view = 0
    mock_row.current_sequence = 0
    mock_row.current_epoch = 0
    mock_row.validator_set_json = ""
    mock_row.slashing_events_json = "[]"

    mock_session = Mock()
    # query().filter_by().first() returns None on first save (insert), then row on load

    class MockQuery:
        def __init__(self, session):
            self.session = session

        def filter_by(self, **kwargs):
            return self

        def first(self):
            return None  # no existing row

    mock_session.query = Mock(return_value=MockQuery(mock_session))

    import contextlib

    @contextlib.contextmanager
    def mock_session_scope(chain_id=""):
        yield mock_session

    # Patch session_scope in the database module
    from unittest.mock import patch

    with patch("aitbc_chain.database.session_scope", mock_session_scope):
        # Save state
        result = consensus.save_state()
        assert result is True
        # Verify session.add was called (insert path since no existing row)
        assert mock_session.add.called
        # And committed — the session scope closes without committing, so a
        # save that only adds silently rolled back and consensus_state stayed
        # empty in production (fixed: commit inside the scope).
        assert mock_session.commit.called

    # Load back exactly what save_state wrote, rather than a hand-rolled copy of its shape.
    # The copy had drifted: it put the raw stake in, which stopped being JSON-serialisable
    # when V23-48 made it a Decimal -- and because nothing here compared the two, a mismatch
    # between the writer and this stand-in reader would never have failed the test.
    saved = mock_session.add.call_args[0][0]
    mock_row.validator_set_json = saved.validator_set_json
    mock_row.slashing_events_json = saved.slashing_events_json
    mock_row.current_view = 2
    mock_row.current_sequence = 5
    mock_row.current_epoch = 1

    mock_session_load = Mock()
    mock_session_load.query = Mock(return_value=_LoadQuery(mock_row))

    @contextlib.contextmanager
    def mock_session_scope_load(chain_id=""):
        yield mock_session_load

    # Create a fresh consensus to load into. load_state=False: the constructor
    # load against the never-materialized chain.db would arm the #5212
    # degraded-refusal before the explicit load below — the load this test
    # exercises is the explicit one under the mock session.
    fresh_consensus = MultiValidatorPoA("test-persist-chain", load_state=False)
    with patch("aitbc_chain.database.session_scope", mock_session_scope_load):
        result = fresh_consensus.load_state()
        assert result is True
    # Validators should be restored
    assert len(fresh_consensus.validators) == 3
    # ...with their stakes intact and still Decimal, not merely counted
    for addr, original in consensus.validators.items():
        restored = fresh_consensus.validators[addr]
        assert isinstance(restored.stake, Decimal)
        assert restored.stake == original.stake
    assert fresh_consensus._pbft_view == 2
    assert fresh_consensus._pbft_sequence == 5
    assert fresh_consensus._current_epoch == 1


def _lock_operational_error():
    import sqlite3

    from sqlalchemy.exc import OperationalError

    return OperationalError("UPDATE consensus_state ...", {}, sqlite3.OperationalError("database is locked"))


def test_save_state_retries_sqlite_lock(monkeypatch):
    """#2192: a 'database is locked' commit failure retries the transaction on
    a fresh session instead of failing every gated persist immediately."""
    import contextlib
    import time as time_mod
    from unittest.mock import patch

    consensus = _make_consensus(3, chain_id="test-busy-retry-chain")
    mock_session = Mock()
    mock_session.commit.side_effect = [_lock_operational_error(), _lock_operational_error(), None]

    class MockQuery:
        def filter_by(self, **kwargs):
            return self

        def first(self):
            return None

    mock_session.query = Mock(return_value=MockQuery())

    calls = []

    @contextlib.contextmanager
    def flaky_scope(chain_id=""):
        calls.append(1)
        yield mock_session

    sleeps = []
    monkeypatch.setattr(time_mod, "sleep", lambda s: sleeps.append(s))

    with patch("aitbc_chain.database.session_scope", flaky_scope):
        assert consensus.save_state() is True

    assert len(calls) == 3
    assert mock_session.commit.call_count == 3
    assert sleeps == [0.5, 1.0]


def test_save_state_non_lock_error_fails_immediately(monkeypatch):
    """#2192: non-lock persistence errors keep the old fail-fast contract —
    no retry, single attempt, False returned."""
    import contextlib
    from unittest.mock import patch

    from sqlalchemy.exc import OperationalError

    consensus = _make_consensus(3, chain_id="test-nonlock-chain")
    mock_session = Mock()
    mock_session.commit.side_effect = OperationalError("INSERT ...", {}, Exception("disk I/O error"))

    class MockQuery:
        def filter_by(self, **kwargs):
            return self

        def first(self):
            return None

    mock_session.query = Mock(return_value=MockQuery())

    calls = []

    @contextlib.contextmanager
    def flaky_scope(chain_id=""):
        calls.append(1)
        yield mock_session

    with patch("aitbc_chain.database.session_scope", flaky_scope):
        assert consensus.save_state() is False

    assert len(calls) == 1


def test_save_state_lock_retry_exhaustion_fails_closed(monkeypatch):
    """#2192: after the retry budget is spent the fail-closed contract holds —
    save_state returns False so callers still refuse to emit gated messages."""
    import contextlib
    import time as time_mod
    from unittest.mock import patch

    consensus = _make_consensus(3, chain_id="test-busy-exhaust-chain")
    mock_session = Mock()
    mock_session.commit.side_effect = _lock_operational_error()

    class MockQuery:
        def filter_by(self, **kwargs):
            return self

        def first(self):
            return None

    mock_session.query = Mock(return_value=MockQuery())

    calls = []

    @contextlib.contextmanager
    def flaky_scope(chain_id=""):
        calls.append(1)
        yield mock_session

    monkeypatch.setattr(time_mod, "sleep", lambda s: None)

    with patch("aitbc_chain.database.session_scope", flaky_scope):
        assert consensus.save_state() is False

    assert len(calls) == 4  # 1 initial + 3 retries


def test_deactivate_absent_from_marks_env_dropped_validators_inactive():
    """A validator dropped from VALIDATOR_SET leaves the rotation but stays
    in the table as inactive — env is the membership source of truth."""
    consensus = _make_consensus(4, chain_id="test-deactivate-chain")
    dropped = "0x0000000000000000000000000000000000000003"
    kept = {a for a in consensus.validators if a != dropped}

    from unittest.mock import patch

    with patch.object(consensus, "save_state", return_value=True) as saved:
        deactivated = consensus.deactivate_absent_from(kept)

    assert deactivated == [dropped]
    assert consensus.validators[dropped].is_active is False
    assert consensus.validators[dropped].role == ValidatorRole.STANDBY
    assert saved.called
    # Active validators untouched
    for addr in kept:
        assert consensus.validators[addr].is_active is True


def test_deactivate_absent_from_is_a_noop_when_all_present():
    consensus = _make_consensus(2, chain_id="test-noop-chain")
    from unittest.mock import patch

    with patch.object(consensus, "save_state", return_value=True) as saved:
        deactivated = consensus.deactivate_absent_from(set(consensus.validators))

    assert deactivated == []
    assert not saved.called


def test_remove_validator_persists_the_deactivation():
    """remove_validator must save: a restart that re-seeds from the row would
    otherwise resurrect the removed validator into the rotation."""
    consensus = _make_consensus(2, chain_id="test-remove-chain")
    addr = "0x0000000000000000000000000000000000000000"

    from unittest.mock import patch

    with patch.object(consensus, "save_state", return_value=True) as saved:
        assert consensus.remove_validator(addr) is True

    assert saved.called
    assert consensus.validators[addr].is_active is False


if __name__ == "__main__":
    pytest.main([__file__])
