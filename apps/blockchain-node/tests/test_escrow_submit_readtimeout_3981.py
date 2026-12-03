"""#3981 ESCROW-SETTLE-SUBMIT-READTIMEOUT-1: a transport failure after the
request was sent is ambiguous — the server may have admitted the tx before
the response was lost. The submit paths must probe sealed+mempool truth and
recover the live leg instead of reporting definitive failure.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from aitbc_chain.rpc import escrow_routes as er
from aitbc_chain.rpc import escrow_routes_submit as ers


def _resp(status: int, payload: dict | None = None):
    import json as _json

    r = httpx.Response(status, content=_json.dumps(payload or {}).encode())
    return r


@pytest.mark.asyncio
async def test_release_timeout_recovers_mempool_admitted_leg():
    """ReadTimeout on the POST + the leg visible in mempool afterwards → the
    submit recovers and returns the hash instead of reporting failure."""
    timeout = httpx.ReadTimeout("timed out")
    with (
        patch.object(er, "_find_existing_release", new=AsyncMock(return_value=None)),
        patch.object(er, "_find_pending_escrow_tx", new=AsyncMock(side_effect=[None, "0xaccepted"])),
        patch.object(er, "_get_settlement_key", return_value="0xkey"),
        patch.object(er, "_get_settlement_address", return_value="0xsender"),
        patch.object(er, "_resolve_chain_account", return_value="0xprovider"),
        patch.object(er, "_settlement_signing_nonce", new=AsyncMock(return_value=7)),
        patch.object(er, "sign_transaction_hash", return_value="0xsig"),
        patch.object(er, "_compute_tx_signing_hash", return_value="0xhash"),
        patch.object(er.SharedHttpClient, "post", new=AsyncMock(side_effect=timeout)),
        patch.object(er, "_chain_id", return_value="c"),
    ):
        result = await ers._submit_payment_tx("0xbuyer", "0xprovider", er.Decimal("1"), "j1", "c1")
    assert result == "0xaccepted"


@pytest.mark.asyncio
async def test_release_timeout_unseen_is_pending_not_lie():
    """Timeout + nothing visible → None (the pass re-drives), and the log no
    longer claims the provider was definitively not paid."""
    timeout = httpx.ReadTimeout("timed out")
    with (
        patch.object(er, "_find_existing_release", new=AsyncMock(return_value=None)),
        patch.object(er, "_find_pending_escrow_tx", new=AsyncMock(return_value=None)),
        patch.object(er, "_get_settlement_key", return_value="0xkey"),
        patch.object(er, "_get_settlement_address", return_value="0xsender"),
        patch.object(er, "_resolve_chain_account", return_value="0xprovider"),
        patch.object(er, "_settlement_signing_nonce", new=AsyncMock(return_value=7)),
        patch.object(er, "sign_transaction_hash", return_value="0xsig"),
        patch.object(er, "_compute_tx_signing_hash", return_value="0xhash"),
        patch.object(er.SharedHttpClient, "post", new=AsyncMock(side_effect=timeout)),
        patch.object(er, "_chain_id", return_value="c"),
        patch.object(er, "_logger") as log,
    ):
        result = await ers._submit_payment_tx("0xbuyer", "0xprovider", er.Decimal("1"), "j1", "c1")
    assert result is None
    error_calls = [str(c) for c in log.error.call_args_list]
    assert not any("NOT paid on-chain" in c for c in error_calls)


@pytest.mark.asyncio
async def test_refund_timeout_recovers_instead_of_raising():
    """The refund path used to raise the transport error into the manual
    residue route (the operator-facing ReadTimeout). With the leg admitted,
    it recovers the hash."""
    timeout = httpx.ReadTimeout("timed out")
    with (
        patch.object(er, "_find_existing_refund", new=AsyncMock(return_value=None)),
        patch.object(er, "_find_pending_escrow_tx", new=AsyncMock(side_effect=[None, "0xrefund-accepted"])),
        patch.object(er, "_get_settlement_key", return_value="0xkey"),
        patch.object(er, "_get_settlement_address", return_value="0xsender"),
        patch.object(er, "_resolve_chain_account", return_value="0xbuyer"),
        patch.object(er, "_settlement_signing_nonce", new=AsyncMock(return_value=7)),
        patch.object(er, "sign_transaction_hash", return_value="0xsig"),
        patch.object(er, "_compute_tx_signing_hash", return_value="0xhash"),
        patch.object(er.SharedHttpClient, "post", new=AsyncMock(side_effect=timeout)),
        patch.object(er, "_chain_id", return_value="c"),
        patch.object(er, "_NODE_WALLET", "0xnode"),
    ):
        result = await ers._submit_refund_tx("0xbuyer", "0xprovider", er.Decimal("1"), "j1", "c1")
    assert result == "0xrefund-accepted"
