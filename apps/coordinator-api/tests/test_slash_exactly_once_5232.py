"""#5232 (AUDIT-COORD-SLASH-SENT-TWICE-1): an incident slash is exactly-once
per (job, condition) — a re-fired decision after a service stop must never
send a second BOND_SLASH.

The #2995 open-row dedup covers only PENDING/EXECUTING rows — "terminal rows
never block". Once the first slash lands EXECUTED (which can happen within
seconds of the send), the dedup is blind: the service stops after sending,
the confirmation pass settles the row while or before the decision flow
re-runs post-restart, and the re-fired decision creates a FRESH row and
burns the provider again. One incident, one slash — the penalty for a
single verification failure is fixed at detection, never repeated.

DOWNTIME is deliberately exempt: the continuous-incident cooldown design
(#G5 follow-up in `_downtime_cooldown_skip`) owns re-slashing there — a new
outage after recovery must still slash.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from coordinator_api.contexts.market.domain.pending_bond_slash import (
    PendingBondSlash,
    PendingBondSlashStatus,
)
from coordinator_api.contexts.market.services.bond_slashing import (
    BondSlashingService,
    SlashingCondition,
)

from test_immediate_slash_marker_4429 import (
    SLASH_MODULE,
    _bonded_setup,
    _chain_bond_listing,
    _pending_rows,
    _utcnow,
    slash_env as _imported_slash_env,
)

# rebind the imported fixtures so they collect under their own names here
# (the house pattern — a plain import collides for ruff F811)
slash_env = _imported_slash_env
chain_bond_listing = _chain_bond_listing

UNITS_PER_AIT = 36_000_000


def _terminal_row(db_session, job, condition: SlashingCondition, status: PendingBondSlashStatus) -> PendingBondSlash:
    """The post-restart state the audit lives on: the first slash's row
    already settled terminal — the chain showed the effect (EXECUTED) or
    the slash verifiably never happened (FAILED/CANCELLED)."""
    now = _utcnow()
    row = PendingBondSlash(
        job_id=job.id,
        bond_id="bond-test",
        bond_pk=1,
        provider_id=job.assigned_miner_id,
        condition=condition.value,
        slash_rate="0.50",
        slash_amount_units=int(Decimal("5") * UNITS_PER_AIT),
        pre_slash_amount_units=int(Decimal("10") * UNITS_PER_AIT),
        evidence="first decision",
        suspension_event_id="",
        detected_at=now - timedelta(hours=1),
        window_ends_at=now - timedelta(hours=1),
        status=status.value,
        submitted_tx_hash="0xlanded" if status == PendingBondSlashStatus.EXECUTED else "",
    )
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    return row


def _wire_chain_accept(mock_client) -> list[dict]:
    client = mock_client.return_value
    posts: list[dict] = []

    def _post(url, json=None, **kw):
        posts.append(dict(json or {}))
        return {"transaction_hash": "0xnewslash"}

    client.post.side_effect = _post
    client.get.side_effect = lambda url, **kw: {"transactions": []} if "/mempool" in url else {"nonce": 0}
    return posts


@pytest.mark.asyncio
async def test_p1_executed_fraud_slash_blocks_refire(db_session, slash_env, monkeypatch):
    """The audit verbatim: the fraud slash already landed EXECUTED; the
    post-restart re-decision must not create a row, must not send a tx."""
    _, job, _ = _bonded_setup(db_session)
    _terminal_row(db_session, job, SlashingCondition.FRAUD, PendingBondSlashStatus.EXECUTED)

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        posts = _wire_chain_accept(mock_client)
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "re-decided after restart")

    assert result["slashed"] is False
    assert "already" in result["reason"].lower(), result
    assert posts == [], f"no second BOND_SLASH may be sent — got {posts}"
    rows = [r for r in _pending_rows(db_session) if r.condition == SlashingCondition.FRAUD.value]
    assert len(rows) == 1, f"exactly one row ever — got {len(rows)}"


@pytest.mark.asyncio
async def test_p2_executed_bad_result_slash_blocks_refire(db_session, slash_env, monkeypatch):
    """The bad-result verification path — the miner.py caller — is the same
    incident shape: exactly once."""
    _, job, _ = _bonded_setup(db_session)
    _terminal_row(db_session, job, SlashingCondition.BAD_RESULT, PendingBondSlashStatus.EXECUTED)

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        posts = _wire_chain_accept(mock_client)
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "zk proof failed again")

    assert result["slashed"] is False
    assert posts == [], f"no second BOND_SLASH — got {posts}"


@pytest.mark.asyncio
async def test_p3_downtime_reslash_after_recovery_undiminished(db_session, slash_env, monkeypatch):
    """Control: the continuous-downtime design — a NEW outage (fresh
    heartbeat after the last slash, cooldown long past) must still slash.
    Exactly-once never applies to downtime."""
    _, job, _ = _bonded_setup(db_session)
    _terminal_row(db_session, job, SlashingCondition.DOWNTIME, PendingBondSlashStatus.EXECUTED)
    # The exactly-once guard must not look at downtime rows at all — the
    # cooldown mechanism owns repetition there. (The cooldown path itself is
    # out of scope: on SQLite it crashes pre-existing on a naive/aware
    # comparison before reaching any decision — a sighting for the ledger,
    # not something this row pins.)

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        posts = _wire_chain_accept(mock_client)
        await BondSlashingService(db_session).slash(job, SlashingCondition.DOWNTIME, "offline again")

    assert len(posts) == 1, f"a new downtime incident must slash — got {len(posts)} submits"


@pytest.mark.asyncio
async def test_p4_failed_terminal_row_does_not_block(db_session, slash_env, monkeypatch):
    """Control: a terminally FAILED row means the slash verifiably never
    happened — exactly-once must not strangle the legitimate retry."""
    _, job, _ = _bonded_setup(db_session)
    _terminal_row(db_session, job, SlashingCondition.FRAUD, PendingBondSlashStatus.FAILED)

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        posts = _wire_chain_accept(mock_client)
        await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "retry after the failure")

    assert len(posts) == 1, f"a never-executed slash must retry — got {len(posts)} submits"


@pytest.mark.asyncio
async def test_p5_different_condition_not_blocked(db_session, slash_env, monkeypatch):
    """Control: exactly-once is per (job, condition) — a fraud finding after
    a bad-result slash is a separate incident with its own penalty."""
    _, job, _ = _bonded_setup(db_session)
    _terminal_row(db_session, job, SlashingCondition.BAD_RESULT, PendingBondSlashStatus.EXECUTED)

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        posts = _wire_chain_accept(mock_client)
        await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "fraud discovered")

    assert len(posts) == 1, f"a distinct incident must slash — got {len(posts)} submits"
