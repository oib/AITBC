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


def test_non_full_hour_marker_is_read_back_in_full(db_session, caplog, monkeypatch):
    """#5273 attack pin: the stamp is read back in full. A failure that
    started at 21:59:30 has genuinely run 118.5 minutes at 23:58 — under the
    2-hour horizon, no page. The old parse cut the stamp at the first colon
    of the time-of-day (reading 21:00), inflating every measurement by the
    within-hour minutes — here to 178 minutes — and paging up to 59 minutes
    early with a wrong duration. The test starts at a non-full-hour time,
    where the truncation actually bites."""
    from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module

    monkeypatch.setattr(bond_slashing_module, "utcnow", lambda: datetime(2026, 12, 24, 23, 58, 0))
    row = _executing_row(db_session)
    stamp = datetime(2026, 12, 24, 21, 59, 30).isoformat()  # 118.5 minutes ago, deep inside its hour
    row.last_error = f"bondread-inconclusive since {stamp}: ValueError bond not found"
    db_session.add(row)
    db_session.commit()
    service = BondSlashingService(db_session)
    with caplog.at_level("CRITICAL"):
        service._bond_read_inconclusive(row, ValueError("still unreadable"))
    assert not any(r.levelname == "CRITICAL" for r in caplog.records), (
        "118.5 minutes of outage paged the operator against a 2-hour horizon — the minutes were dropped in the read-back"
    )
    # and the mirror image: once the outage genuinely crosses two hours the
    # page must fire — the measurement reaches minute/second precision.
    caplog.clear()
    monkeypatch.setattr(bond_slashing_module, "utcnow", lambda: datetime(2026, 12, 25, 0, 0, 30))
    row2 = _read_row(db_session, row.id)
    with caplog.at_level("CRITICAL"):
        service._bond_read_inconclusive(row2, ValueError("still unreadable"))
    assert any(r.levelname == "CRITICAL" for r in caplog.records), (
        "a 2-hour-plus outage never paged — the read-back is broken in the other direction"
    )


def test_good_read_ends_the_measurement(db_session, monkeypatch):
    """#5273 second leg: a successful chain point-read clears the marker —
    the alarm measures one continuous inability, and continuity is broken."""
    import asyncio
    from unittest.mock import patch

    from coordinator_api.contexts.blockchain.services.blockchain import BlockchainService

    row = _executing_row(db_session, row_id="pend-br-good")
    aged = (datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=3)).isoformat()
    row.last_error = f"bondread-inconclusive since {aged}: ValueError x | alerted"
    db_session.add(row)
    db_session.commit()
    service = BondSlashingService(db_session)
    with patch.object(BlockchainService, "get_bond", return_value={"amount": 100, "status": "active"}):
        asyncio.run(service._evaluate_slash_scan(row, {"own_hash": "", "untagged_for_bond": True}))
    persisted = _read_row(db_session, row.id)
    assert persisted.last_error is None or "bondread-inconclusive" not in (persisted.last_error or ""), (
        f"the marker survived a good read — a later unrelated outage would alarm at once: {persisted.last_error!r}"
    )


def test_second_outage_starts_a_fresh_measurement(db_session, caplog):
    """Regression chain of the good-read fix: after the measurement ended,
    a new outage re-stamps from ITS OWN start — it must not inherit the
    first outage's age and page at once."""
    row = _executing_row(db_session, row_id="pend-br-fresh")
    row.last_error = ""
    db_session.add(row)
    db_session.commit()
    service = BondSlashingService(db_session)
    with caplog.at_level("CRITICAL"):
        outcome = service._bond_read_inconclusive(row, ValueError("a new, unrelated outage"))
    assert outcome == "skipped"
    persisted = _read_row(db_session, row.id)
    assert "bondread-inconclusive since" in (persisted.last_error or "")
    assert not any(r.levelname == "CRITICAL" for r in caplog.records), "a seconds-old fresh outage paged the operator"
