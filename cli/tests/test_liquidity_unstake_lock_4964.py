"""#4964 pins: ``liquidity-unstake`` must refuse a still-locked stake.

S99 leg 5: ``wallet liquidity-unstake`` on a 7-day-locked stake printed
"Submitted liquidity unstake ... exit 0" for tx 0x4af93ed6... which the
proposer then apply-rejected ("Stake still locked until ...") — a false
success on a money path. The chain enforcement was always correct; the
wallet path simply had no lock preflight (``liquidity-claim`` keeps none
on purpose — locking is what earns the boosted rate).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, Mock

import pytest

pytest.importorskip("click", reason="cli dependencies not installed")
pytest.importorskip("eth_keys", reason="wallet signing needs eth-keys")

from click.testing import CliRunner  # noqa: E402

from aitbc_cli.commands.wallet import staking as wallet_staking  # noqa: E402
from aitbc_cli.commands.wallet import wallet  # noqa: E402

ADDRESS = "0x" + "aa" * 20
STAKE_ID = "liq_0x14b48374d6b4fb"


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _run(tmp_path, monkeypatch, command, stakes_response, extra_args=None):
    """Drive a wallet liquidity command with a stubbed node.

    ``stakes_response`` is the body ``/rpc/liquidity/stakes/{address}``
    returns; ``None`` simulates the read failing outright.
    """
    captured = {}

    def mock_get(path):
        if "/rpc/liquidity/stakes/" in path:
            if stakes_response is None:
                raise RuntimeError("read down")
            return stakes_response
        if "/account/" in path:
            return {"balance": 10**24, "nonce": 0}
        if "/rpc/transaction/" in path:
            return {}
        return {}

    def mock_post(path, json=None):
        captured["path"] = path
        captured["tx"] = json
        return {"transaction_hash": "0x" + "ab" * 32}

    mock_client = Mock()
    mock_client.get.side_effect = mock_get
    mock_client.post.side_effect = mock_post
    mock_http = MagicMock(return_value=mock_client)

    mock_config = MagicMock()
    mock_config.blockchain_rpc_url = "http://localhost:8202"
    mock_config.wallet_daemon_url = "http://localhost:8108"
    mock_config.chain_id = "test-chain"
    mock_config.node_id = "node0"
    mock_config.data_dir = tmp_path

    w = tmp_path / "w1.json"
    w.write_text(
        json.dumps(
            {
                "address": ADDRESS,
                "balance": 100.0,
                "private_key": "a" * 64,
                "transactions": [],
                "liquidity": [{"stake_id": STAKE_ID, "status": "active", "pool_id": "main"}],
                "created_at": "2024-01-01T00:00:00",
            }
        )
    )

    import aitbc_cli.commands.wallet as wallet_pkg

    monkeypatch.setattr(wallet_staking, "AITBCHTTPClient", mock_http)
    monkeypatch.setattr(wallet_staking, "get_config", lambda: mock_config)
    monkeypatch.setattr(wallet_pkg, "get_config", lambda: mock_config)
    monkeypatch.setattr("aitbc_cli.utils.chain_id.get_chain_id", lambda *a, **k: "test-chain")
    monkeypatch.setattr("aitbc_cli.utils.dual_mode_wallet_adapter.DualModeWalletAdapter", MagicMock())

    result = CliRunner().invoke(
        wallet,
        ["--wallet-path", str(w), command, "--stake-id", STAKE_ID, *(extra_args or [])],
        obj={"output_format": "json"},
    )
    saved = json.loads(w.read_text())
    return result, captured, saved


def _stakes(locked_until):
    return {
        "stakes": [
            {
                "stake_id": STAKE_ID,
                "pool_id": "main",
                "amount": 360000,
                "locked_until": locked_until,
                "status": "active",
            }
        ]
    }


def test_locked_stake_refuses_before_submit(tmp_path, monkeypatch):
    """The player's verbatim repro: locked_until in the future -> non-zero
    exit, lock message, and NO transaction ever reaches /rpc/transaction."""
    locked = _iso(datetime.now(UTC) + timedelta(days=7))
    result, captured, saved = _run(tmp_path, monkeypatch, "liquidity-unstake", _stakes(locked))

    assert result.exit_code != 0, result.output
    assert "still locked until" in result.output
    assert "/rpc/transaction" not in captured.get("path", "")
    # the local record must not be marked completed for a refused withdraw
    assert saved["liquidity"][0]["status"] == "active"


def test_expired_lock_submits(tmp_path, monkeypatch):
    """Once locked_until has passed the withdraw proceeds normally."""
    expired = _iso(datetime.now(UTC) - timedelta(seconds=1))
    result, captured, _ = _run(tmp_path, monkeypatch, "liquidity-unstake", _stakes(expired))

    assert result.exit_code == 0, result.output
    tx = captured.get("tx") or {}
    assert tx.get("type") == "LIQUIDITY_WITHDRAW"
    assert "/rpc/transaction" in captured.get("path", "")


def test_naive_locked_until_treated_as_utc(tmp_path, monkeypatch):
    """The API serializes naive datetimes without an offset — the check
    must still fire (same UTC assumption build-withdraw applies)."""
    naive_future = (datetime.now(UTC) + timedelta(days=1)).replace(tzinfo=None).isoformat()
    result, captured, _ = _run(tmp_path, monkeypatch, "liquidity-unstake", _stakes(naive_future))

    assert result.exit_code != 0, result.output
    assert "still locked until" in result.output
    assert "/rpc/transaction" not in captured.get("path", "")


def test_claim_on_locked_stake_still_allowed(tmp_path, monkeypatch):
    """Claims are the point of locking (boosted rewards) — the preflight
    must not leak into liquidity-claim."""
    locked = _iso(datetime.now(UTC) + timedelta(days=7))
    result, captured, _ = _run(tmp_path, monkeypatch, "liquidity-claim", _stakes(locked))

    assert result.exit_code == 0, result.output
    tx = captured.get("tx") or {}
    assert tx.get("type") == "LIQUIDITY_CLAIM"


def test_stake_read_failure_defers_to_write_path(tmp_path, monkeypatch):
    """When the stakes read itself fails the command must not block —
    the node remains the authority (same degraded mode as #2739)."""
    result, captured, _ = _run(tmp_path, monkeypatch, "liquidity-unstake", None)

    assert result.exit_code == 0, result.output
    tx = captured.get("tx") or {}
    assert tx.get("type") == "LIQUIDITY_WITHDRAW"
    assert "/rpc/transaction" in captured.get("path", "")
