"""#5193 case 3 pins — a bond the node cannot answer must not spin silently
forever: the first inconclusive read stamps a persistent marker, and past
the alert horizon the row surfaces once at critical level for an operator —
never terminal on a guess.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlmodel import select as sa_select

from coordinator_api.contexts.market.domain.pending_bond_slash import PendingBondSlash, PendingBondSlashStatus
from coordinator_api.contexts.market.services.bond_slashing import BondSlashingService


def _executing_row(db_session, row_id: str = "pend-br-1") -> PendingBondSlash:
    row = PendingBondSlash(
        id=row_id,
        job_id="job-br",
        bond_id="bond-gone",
        provider_id="miner1",
        condition="fraud",
        slash_rate="0.5",
        slash_amount_units=100,
        pre_slash_amount_units=1000,
        status=PendingBondSlashStatus.EXECUTING.value,
        submitted_tx_hash="0xown",
        detected_at=datetime.now(UTC).replace(tzinfo=None),
        window_ends_at=datetime.now(UTC).replace(tzinfo=None),
    )
    db_session.add(row)
    db_session.commit()
    return row


def _read_row(db_session, row_id: str) -> PendingBondSlash:
    db_session.expire_all()
    return db_session.exec(sa_select(PendingBondSlash).where(PendingBondSlash.id == row_id)).one()


def test_first_inconclusive_read_stamps_the_marker(db_session):
    row = _executing_row(db_session)
    service = BondSlashingService(db_session)
    outcome = service._bond_read_inconclusive(row, ValueError("bond not found"))
    assert outcome == "skipped"
    persisted = _read_row(db_session, row.id)
    assert "bondread-inconclusive since" in persisted.last_error


def test_fresh_marker_does_not_alert(db_session, caplog):
    row = _executing_row(db_session)
    row.last_error = f"bondread-inconclusive since {datetime.now(UTC).replace(tzinfo=None).isoformat()}: x"
    db_session.add(row)
    db_session.commit()
    service = BondSlashingService(db_session)
    with caplog.at_level("CRITICAL"):
        outcome = service._bond_read_inconclusive(row, ValueError("still unreadable"))
    assert outcome == "skipped"
    assert not any(r.levelname == "CRITICAL" for r in caplog.records), "a fresh unreadable read paged the operator"


def test_aged_marker_alerts_once_and_never_guesses_terminal(db_session, caplog):
    """Attack pin (the audit's case 3 end-state): past the horizon the row
    surfaces at critical level — once — and stays executing. It must never
    end in a guessed terminal state."""
    row = _executing_row(db_session)
    aged = (datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=3)).isoformat()
    row.last_error = f"bondread-inconclusive since {aged}: x"
    db_session.add(row)
    db_session.commit()
    service = BondSlashingService(db_session)
    with caplog.at_level("CRITICAL"):
        outcome = service._bond_read_inconclusive(row, ValueError("still unreadable"))
    assert outcome == "skipped"
    criticals = [r for r in caplog.records if r.levelname == "CRITICAL"]
    assert criticals, "an hours-long unreadable bond never surfaced — the never-ending silent spin"
    persisted = _read_row(db_session, row.id)
    assert persisted.status == PendingBondSlashStatus.EXECUTING.value, "the row was terminally guessed"
    # second pass: no repeat page
    caplog.clear()
    with caplog.at_level("CRITICAL"):
        service._bond_read_inconclusive(persisted, ValueError("still unreadable"))
    assert not any(r.levelname == "CRITICAL" for r in caplog.records), "the alert repeated — paging every pass"
