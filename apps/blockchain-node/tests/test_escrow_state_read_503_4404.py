"""#4404: escrow release/refund fail closed when the escrow-state read fails.

The release and refund routes used to swallow a failed escrow-row read
(``_DB_PROBE_ERRORS`` → warning) and settle anyway, skipping the
already-released/refunded guards — an unreadable row read as "no row". They
now answer 503 and the caller retries. The settlement dedupe probes
(``_find_existing_release`` / ``_find_existing_refund`` /
``_find_pending_escrow_tx``) gained a ``strict`` mode for the same reason:
an unanswered lookup must not read as "no existing settlement" and sign a
duplicate leg.
"""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, Response
from sqlalchemy.exc import SQLAlchemyError

from .test_escrow_lock_gate import (
    _env,
    _funded_contract,
    _mgr,
    _patches,
    _record,
    _reload_routes,
    _session_scope,
)


def _route_patches(er, *, mgr, scope, lock_hash="0xlockhash"):
    return _patches(er, mgr=mgr, scope=scope, lock_hash=lock_hash)


@pytest.mark.asyncio
async def test_release_state_read_failure_returns_503(monkeypatch):
    """A failed escrow-row read must not read as 'no row' and settle."""
    _env(monkeypatch)
    er = _reload_routes()
    record = _record()
    mgr = _mgr()
    scope, _session = _session_scope(record)
    patches = _route_patches(er, mgr=mgr, scope=scope)
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patch.object(er, "_read_release_row", new=MagicMock(side_effect=SQLAlchemyError("boom"))),
        patches[4],
        patches[5],
        patches[6],
        patches[7] as submit_pay,
        patches[8],
        patches[9],
        patches[10],
    ):
        with pytest.raises(HTTPException) as excinfo:
            await er.release_escrow("job-1", {}, Response())
    assert excinfo.value.status_code == 503
    mgr.release_payment.assert_not_awaited()
    submit_pay.assert_not_awaited()
    assert record.released_at is None
    assert record.status == "locked"


@pytest.mark.asyncio
async def test_release_state_read_retry_after_failure_settles(monkeypatch):
    """The 503 is retryable: once the read recovers the release proceeds."""
    _env(monkeypatch)
    er = _reload_routes()
    record = _record()
    mgr = _mgr()
    scope, _session = _session_scope(record)
    patches = _route_patches(er, mgr=mgr, scope=scope)
    read = MagicMock(side_effect=[SQLAlchemyError("boom"), record])
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patch.object(er, "_read_release_row", new=read),
        patches[4],
        patches[5],
        patches[6],
        patches[7] as submit_pay,
        patches[8],
        patches[9],
        patches[10],
    ):
        with pytest.raises(HTTPException) as excinfo:
            await er.release_escrow("job-1", {}, Response())
        assert excinfo.value.status_code == 503
        result = await er.release_escrow("job-1", {}, Response())
    assert result["success"] is True
    assert result["tx_hash"] == "0xreleasehash"
    submit_pay.assert_awaited_once()
    assert record.released_at is not None


@pytest.mark.asyncio
async def test_refund_state_read_failure_returns_503(monkeypatch):
    """Same fail-closed rule on the refund leg."""
    _env(monkeypatch)
    er = _reload_routes()
    record = _record()
    mgr = _mgr(contract=_funded_contract(er))
    scope, _session = _session_scope(record)
    patches = _route_patches(er, mgr=mgr, scope=scope)
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        patches[6],
        patches[7],
        patches[8] as submit_refund,
        patch.object(er, "_read_refund_row", new=MagicMock(side_effect=SQLAlchemyError("boom"))),
        patches[9],
        patches[10],
    ):
        with pytest.raises(HTTPException) as excinfo:
            await er.refund_escrow("job-1", {"reason": "test"}, response=Response())
    assert excinfo.value.status_code == 503
    mgr.refund_contract.assert_not_awaited()
    submit_refund.assert_not_awaited()
    assert record.refunded_at is None
    assert record.status == "locked"


@pytest.mark.asyncio
async def test_refund_state_read_retry_after_failure_settles(monkeypatch):
    """The refund 503 is retryable too."""
    _env(monkeypatch)
    er = _reload_routes()
    record = _record()
    mgr = _mgr(contract=_funded_contract(er))
    scope, _session = _session_scope(record)
    patches = _route_patches(er, mgr=mgr, scope=scope)

    row = er._RefundRow(record, record.amount, False, False)
    read = MagicMock(side_effect=[SQLAlchemyError("boom"), row])
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        patches[6],
        patches[7],
        patches[8] as submit_refund,
        patch.object(er, "_read_refund_row", new=read),
        patches[9],
        patches[10],
    ):
        with pytest.raises(HTTPException) as excinfo:
            await er.refund_escrow("job-1", {"reason": "test"}, response=Response())
        assert excinfo.value.status_code == 503
        result = await er.refund_escrow("job-1", {"reason": "test"}, response=Response())
    assert result["success"] is True
    assert result["refund_tx_hash"] == "0xrefundhash"
    submit_refund.assert_awaited_once()
    assert record.refunded_at is not None


@pytest.mark.asyncio
async def test_find_existing_release_strict_raises_503_on_probe_failure(monkeypatch):
    """strict=True turns an unanswered lookup into 503; default stays quiet."""
    _env(monkeypatch)
    er = _reload_routes()
    with patch.object(er.SharedHttpClient, "get", new_callable=AsyncMock, side_effect=RuntimeError("connection refused")):
        assert await er._find_existing_release("job-1") is None
        with pytest.raises(HTTPException) as excinfo:
            await er._find_existing_release("job-1", strict=True)
    assert excinfo.value.status_code == 503


@pytest.mark.asyncio
async def test_find_existing_refund_strict_raises_503_on_non_200(monkeypatch):
    _env(monkeypatch)
    er = _reload_routes()
    mock_response = MagicMock()
    mock_response.status_code = 500
    mock_response.json.return_value = {}
    with patch.object(er.SharedHttpClient, "get", new_callable=AsyncMock, return_value=mock_response):
        assert await er._find_existing_refund("job-1") is None
        with pytest.raises(HTTPException) as excinfo:
            await er._find_existing_refund("job-1", strict=True)
    assert excinfo.value.status_code == 503


@pytest.mark.asyncio
async def test_find_pending_escrow_tx_strict_raises_503_on_probe_failure(monkeypatch):
    _env(monkeypatch)
    er = _reload_routes()
    with patch.object(er.SharedHttpClient, "get", new_callable=AsyncMock, side_effect=RuntimeError("connection refused")):
        assert await er._find_pending_escrow_tx("job-1", "ESCROW_RELEASE") is None
        with pytest.raises(HTTPException) as excinfo:
            await er._find_pending_escrow_tx("job-1", "ESCROW_RELEASE", strict=True)
    assert excinfo.value.status_code == 503


@pytest.mark.asyncio
async def test_submit_payment_tx_refuses_when_dedupe_probe_unavailable(monkeypatch):
    """A dedupe-probe outage must stop the release submit, not sign a duplicate."""
    _env(monkeypatch)
    er = _reload_routes()
    with (
        patch.object(er.SharedHttpClient, "get", new_callable=AsyncMock, side_effect=RuntimeError("connection refused")),
        patch.object(er, "_submit_market_signed", new_callable=AsyncMock) as mock_submit,
    ):
        with pytest.raises(HTTPException) as excinfo:
            await er._submit_payment_tx(
                "0x1111111111111111111111111111111111111111",
                "0x2222222222222222222222222222222222222222",
                Decimal("1.0"),
                "job-1",
                "c1",
            )
    assert excinfo.value.status_code == 503
    mock_submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_submit_refund_tx_refuses_when_dedupe_probe_unavailable(monkeypatch):
    """Same on the refund leg: the truth-probe recovery re-raises the 503."""
    _env(monkeypatch)
    er = _reload_routes()
    with (
        patch.object(er.SharedHttpClient, "get", new_callable=AsyncMock, side_effect=RuntimeError("connection refused")),
        patch.object(er, "_submit_market_signed", new_callable=AsyncMock) as mock_submit,
    ):
        with pytest.raises(HTTPException) as excinfo:
            await er._submit_refund_tx(
                "0x1111111111111111111111111111111111111111",
                "0x2222222222222222222222222222222222222222",
                Decimal("1.0"),
                "job-1",
                "c1",
            )
    assert excinfo.value.status_code == 503
    mock_submit.assert_not_awaited()
