"""#4463 (AUDIT-LAND-BOND-SLASH-SCAN-WINDOW-CEILING-1): the reclaim's sealed
``BOND_SLASH`` scan must page backwards through the authority's history
instead of declaring "cannot tell" on a full first page.

``_sealed_slash_scan`` previously fetched one ``_SEALED_SLASH_SCAN_LIMIT``
page and returned ``None`` whenever it came back full — once the slash
authority had >= LIMIT lifetime BOND_SLASH txs, EVERY stale EXECUTING row
was skipped forever. The scan now walks ``before_id`` (newest-first) until
it finds the row's own tagged tx, exhausts history (short page), or reaches
txs older than the row's first submit; the page cap remains the
inconclusive bound.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from eth_account import Account

from coordinator_api.contexts.market.domain.pending_bond_slash import (
    PendingBondSlash,
    PendingBondSlashStatus,
)
from coordinator_api.contexts.market.services.bond_slashing import (
    _SEALED_SLASH_SCAN_LIMIT,
    _SEALED_SLASH_SCAN_MAX_PAGES,
    BondSlashingService,
)

SLASH_MODULE = "coordinator_api.contexts.market.services.bond_slashing"

T0 = datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
def slash_env(monkeypatch):
    account = Account.create()
    monkeypatch.setenv("BOND_SLASH_AUTHORITY_ADDRESS", account.address)
    monkeypatch.setenv("BOND_SLASH_PRIVATE_KEY", account.key.hex())
    monkeypatch.setenv("BOND_BURN_ADDRESS", "0x3333333333333333333333333333333333333333")
    return account


def _row(created_at=T0, row_id: str = "ps_pin00000001") -> PendingBondSlash:
    return PendingBondSlash(
        id=row_id,
        job_id="job-pin",
        bond_id="bond-x",
        # #5047: the field is compute-units now — 36M matches the 1-AIT
        # payloads _tx() builds, same match the old whole-AIT 1 produced.
        slash_amount_units=36_000_000,
        pre_slash_amount_units=36_000_000,
        detected_at=created_at,
        window_ends_at=created_at + timedelta(hours=1),
        status=PendingBondSlashStatus.EXECUTING.value,
        created_at=created_at,
    )


def _tx(
    tid: int,
    created_at: datetime,
    *,
    tag: str | None = None,
    tx_hash: str | None = None,
    include_id: bool = True,
) -> dict:
    payload: dict = {"bond_id": "bond-x", "amount": 36_000_000}
    if tag is not None:
        payload["pending_id"] = tag
    tx = {
        "tx_hash": tx_hash or f"0xtx{tid}",
        "type": "BOND_SLASH",
        "status": "confirmed",
        "block_height": 100 + tid,
        "created_at": created_at.isoformat(),
        "payload": payload,
    }
    if include_id:
        tx["transaction_id"] = tid
    return tx


def _foreign_page(start_id: int, count: int, created_at: datetime) -> list[dict]:
    """``count`` sealed txs tagged for OTHER rows, ids start_id-count+1..start_id."""
    return [_tx(start_id - i, created_at, tag=f"ps_other{i:08d}") for i in range(count)]


def _scan(db_session, row, pages, *, repeat_last: bool = False):
    """Run ``_sealed_slash_scan`` with ``get_json`` serving ``pages`` in order.

    A page entry may be an Exception instance, which ``get_json`` raises.
    With ``repeat_last`` the final page is served forever once the queue
    drains. Returns ``(result, calls)`` — calls are the params dicts seen.
    """
    calls: list[dict] = []
    queue = list(pages)

    def _get_json(url, params=None, **_kw):
        calls.append(dict(params or {}))
        if queue:
            item = queue.pop(0)
        elif repeat_last and pages:
            item = pages[-1]
        else:
            return []
        if isinstance(item, Exception):
            raise item
        return item

    with patch(f"{SLASH_MODULE}.AITBCHTTPClient") as mock_client:
        mock_client.return_value.get_json.side_effect = _get_json
        result = BondSlashingService(db_session)._sealed_slash_scan(row)
    return result, calls


def test_full_first_page_pages_to_own_tagged_tx(db_session, slash_env):
    """#4463 core scenario: >= LIMIT lifetime slash txs used to pin every
    stale row at 'cannot tell'. The own tagged tx on page 2 must now be
    found, paged via before_id = lowest id of page 1."""
    row = _row()
    page1 = _foreign_page(2000, _SEALED_SLASH_SCAN_LIMIT, T0 + timedelta(minutes=1))
    own = _tx(1900, T0 + timedelta(minutes=2), tag=row.id, tx_hash="0xown")
    result, calls = _scan(db_session, row, [page1, [own]])

    assert result == {"own_hash": "0xown", "untagged_for_bond": False}
    assert len(calls) == 2
    assert "before_id" not in calls[0]
    assert calls[1]["before_id"] == 1901  # lowest transaction_id of page 1
    assert calls[1]["sender"] == slash_env.address
    assert calls[1]["transaction_type"] == "BOND_SLASH"


def test_short_second_page_exhausts_history(db_session, slash_env):
    """A full first page followed by a short page means history is
    exhausted — the scan concludes 'no own tx' instead of staying blind."""
    row = _row()
    page1 = _foreign_page(2000, _SEALED_SLASH_SCAN_LIMIT, T0 + timedelta(minutes=1))
    page2 = _foreign_page(1900, 3, T0 + timedelta(minutes=1))
    result, calls = _scan(db_session, row, [page1, page2])

    assert result == {"own_hash": None, "untagged_for_bond": False}
    assert len(calls) == 2


def test_untagged_match_found_on_later_page(db_session, slash_env):
    """The legacy untagged bond+amount match still works when it sits
    deeper than the first page."""
    row = _row()
    page1 = _foreign_page(2000, _SEALED_SLASH_SCAN_LIMIT, T0 + timedelta(minutes=1))
    untagged = _tx(1900, T0 + timedelta(minutes=2))  # no pending_id tag
    result, _calls = _scan(db_session, row, [page1, [untagged]])

    assert result == {"own_hash": None, "untagged_for_bond": True}


def test_txs_older_than_first_submit_stop_the_scan(db_session, slash_env):
    """The horizon bound: once a page reaches txs older than the row's
    first submit (created_at minus clock skew), deeper history cannot be
    this row's — the scan stops even on a full page and even if a
    (physically impossible) older own-tagged tx sits below."""
    row = _row(created_at=T0)
    page1 = _foreign_page(2000, _SEALED_SLASH_SCAN_LIMIT, T0 + timedelta(minutes=1))
    too_old = _tx(
        1900,
        T0 - timedelta(hours=1),  # older than created_at - 5min skew
        tag=row.id,
        tx_hash="0xancient",
    )
    result, calls = _scan(db_session, row, [page1, [too_old]])

    assert result == {"own_hash": None, "untagged_for_bond": False}
    assert len(calls) == 2  # stopped at the horizon, no third page


def test_page_cap_is_the_remaining_cannot_tell_bound(db_session, slash_env):
    """An authority with more slash history than MAX_PAGES pages still
    returns None ('cannot tell') rather than scanning forever."""
    row = _row()
    page = _foreign_page(2000, _SEALED_SLASH_SCAN_LIMIT, T0 + timedelta(minutes=1))
    result, calls = _scan(db_session, row, [page], repeat_last=True)

    assert result is None
    assert len(calls) == _SEALED_SLASH_SCAN_MAX_PAGES


def test_full_page_without_transaction_id_cannot_page(db_session, slash_env):
    """A full page whose rows carry no transaction_id gives no before_id
    cursor — the scan stays inconclusive instead of looping or guessing."""
    row = _row()
    page = _foreign_page(2000, _SEALED_SLASH_SCAN_LIMIT, T0 + timedelta(minutes=1))
    for tx in page:
        tx.pop("transaction_id")
    result, calls = _scan(db_session, row, [page])

    assert result is None
    assert len(calls) == 1


def test_probe_failure_mid_scan_returns_none(db_session, slash_env):
    """A get_json failure on page 2 is 'cannot tell' — same contract as a
    first-page failure, never a resubmit-on-guess."""
    row = _row()
    page1 = _foreign_page(2000, _SEALED_SLASH_SCAN_LIMIT, T0 + timedelta(minutes=1))
    result, calls = _scan(db_session, row, [page1, ValueError("rpc down")])

    assert result is None
    assert len(calls) == 2


def test_own_tagged_tx_on_first_short_page(db_session, slash_env):
    """Regression: the common case — a short first page containing the
    row's own tagged tx — resolves in a single unfiltered-shape fetch."""
    row = _row()
    own = _tx(42, T0 + timedelta(minutes=1), tag=row.id, tx_hash="0xown")
    result, calls = _scan(db_session, row, [[own]])

    assert result == {"own_hash": "0xown", "untagged_for_bond": False}
    assert len(calls) == 1
    assert "before_id" not in calls[0]
