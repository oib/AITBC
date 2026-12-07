"""#4406 AUDIT-VAR-CLI-NONCE-FABRICATED-ZERO-ON-LOOKUP-FAILURE-1.

Several CLI signing paths turned a missing ``nonce`` key (or a degraded
account lookup) into nonce 0 and signed anyway — wallet bridge sell-lock,
exchange-island order/cancel, governance txs, and the market exchange
treasury mint. The strict paths (``transactions send``, ``wallet send``)
already abort. These pins assert each fixed site refuses before signing
when the account response carries no nonce, and still signs when it does.
"""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

pytest.importorskip("click")

from aitbc_cli.commands import exchange_island as ei
from aitbc_cli.commands import governance as gov
from aitbc_cli.commands.market import exchange as mkt_exchange
from aitbc_cli.commands.wallet import bridge as wallet_bridge
from aitbc_cli.utils.error_handling import CLIError

ADDRESS = "0x" + "11" * 20
PROVIDER = "0x" + "22" * 20
PRIVATE_KEY = "0x" + "11" * 32
EI_MODULE = "aitbc_cli.commands.exchange_island"
GOV_MODULE = "aitbc_cli.commands.governance"
MKT_MODULE = "aitbc_cli.commands.market.exchange"
BRIDGE_MODULE = "aitbc_cli.commands.wallet.bridge"


@pytest.fixture
def runner():
    return CliRunner()


# --- market exchange treasury (_treasury_sender_nonce) ----------------------


def _httpx_response(status_code: int, payload: dict):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = json.dumps(payload)
    return resp


def test_treasury_nonce_missing_key_aborts() -> None:
    """A 200 account response without 'nonce' must not become nonce 0."""
    with patch("httpx.get", return_value=_httpx_response(200, {"balance": 5})):
        with pytest.raises(click.Abort):
            mkt_exchange._treasury_sender_nonce(ADDRESS, "http://rpc")


def test_treasury_nonce_present_returns_int() -> None:
    with patch("httpx.get", return_value=_httpx_response(200, {"nonce": 7, "balance": 5})):
        assert mkt_exchange._treasury_sender_nonce(ADDRESS, "http://rpc") == 7


def test_treasury_nonce_non_dict_aborts() -> None:
    resp = _httpx_response(200, {})
    resp.json.return_value = ["not", "a", "dict"]
    with patch("httpx.get", return_value=resp):
        with pytest.raises(click.Abort):
            mkt_exchange._treasury_sender_nonce(ADDRESS, "http://rpc")


# --- governance -------------------------------------------------------------


def test_governance_account_lookup_failure_raises() -> None:
    """_get_governance_account must not degrade to {} — that fed nonce 0."""
    client = MagicMock()
    client.get.side_effect = RuntimeError("rpc down")
    with pytest.raises(Exception, match="cannot fetch account"):
        gov._get_governance_account(client, ADDRESS, "test-chain")


def test_governance_sign_refuses_missing_nonce() -> None:
    """_sign_governance_tx with an account lacking 'nonce' refuses."""
    client = MagicMock()
    with pytest.raises(Exception, match="no nonce"):
        gov._sign_governance_tx(
            client,
            "test-chain",
            PRIVATE_KEY,
            ADDRESS,
            "GOVERNANCE_VOTE",
            {"proposal_id": "p1"},
            account={"balance": 10},
        )


def test_governance_sign_uses_real_nonce() -> None:
    client = MagicMock()
    tx = gov._sign_governance_tx(
        client,
        "test-chain",
        PRIVATE_KEY,
        ADDRESS,
        "GOVERNANCE_VOTE",
        {"proposal_id": "p1"},
        account={"nonce": 9, "balance": 10},
    )
    assert tx["nonce"] == 9
    assert tx["signature"]


# --- exchange-island order path (_build_exchange_tx) ------------------------


def _ei_patches(account_response):
    client = MagicMock()
    client.get.return_value = account_response
    return (
        patch(f"{EI_MODULE}.safe_load_credentials", return_value={"u": "creds"}),
        patch(f"{EI_MODULE}.get_rpc_endpoint", return_value="http://exchange"),
        patch(f"{EI_MODULE}.get_chain_id", return_value="test-chain"),
        patch(f"{EI_MODULE}.get_island_id", return_value="island-1"),
        patch(
            f"{EI_MODULE}.load_wallet_for_payment",
            return_value=(ADDRESS, PRIVATE_KEY, "w1"),
        ),
        patch(f"{EI_MODULE}.AITBCHTTPClient", return_value=client),
        client,
    )


def test_exchange_island_order_refuses_missing_nonce() -> None:
    """Order signing with a nonce-less account response aborts pre-sign."""
    p1, p2, p3, p4, p5, p6, client = _ei_patches({"balance": 10})
    with p1, p2, p3, p4, p5, p6:
        with pytest.raises(CLIError, match="no nonce"):
            ei._build_exchange_tx(None, "buy", Decimal("1"), "ETH", None, None, None, None, False)
    client.post.assert_not_called()


def test_exchange_island_order_signs_real_nonce() -> None:
    p1, p2, p3, p4, p5, p6, client = _ei_patches({"nonce": 4, "balance": 10})
    with p1, p2, p3, p4, p5, p6:
        result = ei._build_exchange_tx(None, "buy", Decimal("1"), "ETH", None, None, None, None, False)
    assert result is not None
    tx_data, _order_id, _client = result
    assert tx_data["nonce"] == 4
    assert tx_data["signature"]


# --- wallet bridge sell-lock -------------------------------------------------


def _sell_lock_mocks(account_response):
    """Patch chain for sell_lock up to and including the account nonce read."""
    wallet_data = {"address": ADDRESS, "private_key": PRIVATE_KEY}
    hub_client = MagicMock()
    hub_client.get.return_value = {
        "kind": "quote",
        "status": "quoted",
        "escrow_address": PROVIDER,
        "ait_amount": "1.0",
    }
    rpc_client = MagicMock()
    rpc_client.get.return_value = account_response
    rpc_client.post.return_value = {"transaction_hash": "0x" + "ab" * 32}
    return (
        patch(f"{BRIDGE_MODULE}._resolve_wallet", return_value=wallet_data),
        patch(f"{BRIDGE_MODULE}._hub_bridge_client", return_value=hub_client),
        patch(f"{BRIDGE_MODULE}.get_config", return_value=MagicMock(blockchain_rpc_url="http://rpc")),
        patch(f"{BRIDGE_MODULE}.resolve_chain_id", return_value="test-chain"),
        patch(f"{BRIDGE_MODULE}.AITBCHTTPClient", return_value=rpc_client),
        rpc_client,
    )


def test_sell_lock_refuses_missing_nonce(runner) -> None:
    """The sell-lock TRANSFER must not be signed at a fabricated nonce 0."""
    p1, p2, p3, p4, p5, rpc_client = _sell_lock_mocks({"balance": 10})
    with p1, p2, p3, p4, p5:
        result = runner.invoke(
            wallet_bridge.sell_lock,
            ["--quote-id", "sellq_1", "--wallet-name", "w"],
            obj={},
        )
    assert result.exit_code != 0
    assert "no nonce" in result.output
    rpc_client.post.assert_not_called()


def test_sell_lock_signs_real_nonce(runner) -> None:
    p1, p2, p3, p4, p5, rpc_client = _sell_lock_mocks({"nonce": 12, "balance": 10})
    with p1, p2, p3, p4, p5:
        result = runner.invoke(
            wallet_bridge.sell_lock,
            ["--quote-id", "sellq_1", "--wallet-name", "w"],
            obj={},
        )
    assert result.exit_code == 0, result.output
    posted = rpc_client.post.call_args.kwargs["json"]
    assert posted["nonce"] == 12
    assert posted["signature"]
