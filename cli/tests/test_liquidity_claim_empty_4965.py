"""#4965 pins: ``liquidity-claim`` must refuse a stake with no pending rewards.

S99 leg 8: two repeat ``wallet liquidity-claim`` submits on
``liq_0xfbc28b5bcb0de0`` (``rewards_pending=0``) both printed "Submitted
liquidity claim" exit 0 — txs ``0xa5701f8e…`` and ``0xbcf40762…``. Apply
treats a zero-reward claim as a fee-burning no-op
(``(True, "No rewards to claim")``), so the success line implied a reward
claim that could never move anything.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, Mock

import pytest

pytest.importorskip("click", reason="cli dependencies not installed")
pytest.importorskip("eth_keys", reason="wallet signing needs eth-keys")

from click.testing import CliRunner  # noqa: E402

from aitbc_cli.commands.wallet import staking as wallet_staking  # noqa: E402
from aitbc_cli.commands.wallet import wallet  # noqa: E402

ADDRESS = "0x" + "aa" * 20
STAKE_ID = "liq_0xfbc28b5bcb0de0"


def _run(tmp_path, monkeypatch, command, stake_extra, extra_args=None):
    """Drive a wallet liquidity command with a stubbed node.

    ``stake_extra`` is merged into the single stake record returned by
    ``/rpc/liquidity/stakes/{address}``; pass ``None`` to simulate the
    read failing outright.
    """
    captured = {}

    def mock_get(path):
        if "/rpc/liquidity/stakes/" in path:
            if stake_extra is None:
                raise RuntimeError("read down")
            return {
                "stakes": [
                    {
                        "stake_id": STAKE_ID,
                        "pool_id": "default",
                        "amount": 360000,
                        "locked_until": "2020-01-01T00:00:00",
                        "status": "active",
                        **stake_extra,
                    }
                ]
            }
        if "/account/" in path:
            return {"balance": 10**24, "nonce": 0}
        if "/rpc/transaction/" in path:
            return {}
        return {}

    def mock_post(path, json=None):
        captured["path"] = path
        captured["tx"] = json
        return {"transaction_hash": "0x" + "cd" * 32}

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
                "liquidity": [{"stake_id": STAKE_ID, "status": "active", "pool_id": "default"}],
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
    return result, captured


def test_zero_pending_rewards_refuses_before_submit(tmp_path, monkeypatch):
    """The player's verbatim repro: rewards_pending=0 -> non-zero exit,
    honest message, and NO transaction ever reaches /rpc/transaction."""
    result, captured = _run(tmp_path, monkeypatch, "liquidity-claim", {"rewards_pending": 0})

    assert result.exit_code != 0, result.output
    assert "no pending rewards" in result.output
    assert "/rpc/transaction" not in captured.get("path", "")


def test_scientific_zero_pending_refuses(tmp_path, monkeypatch):
    """The endpoint can serialize Decimal('0E-18')-style values — the
    check must still fire."""
    result, captured = _run(tmp_path, monkeypatch, "liquidity-claim", {"rewards_pending": "0E-18"})

    assert result.exit_code != 0, result.output
    assert "no pending rewards" in result.output
    assert "/rpc/transaction" not in captured.get("path", "")


def test_pending_rewards_submits(tmp_path, monkeypatch):
    """A stake with rewards pending claims normally."""
    result, captured = _run(tmp_path, monkeypatch, "liquidity-claim", {"rewards_pending": 123456789})

    assert result.exit_code == 0, result.output
    tx = captured.get("tx") or {}
    assert tx.get("type") == "LIQUIDITY_CLAIM"
    assert "/rpc/transaction" in captured.get("path", "")


def test_missing_rewards_pending_defers_to_write_path(tmp_path, monkeypatch):
    """Older nodes may not expose rewards_pending — absence must not
    block the write (same degraded mode as the other preflights)."""
    result, captured = _run(tmp_path, monkeypatch, "liquidity-claim", {})

    assert result.exit_code == 0, result.output
    tx = captured.get("tx") or {}
    assert tx.get("type") == "LIQUIDITY_CLAIM"


def test_unparsable_rewards_pending_defers(tmp_path, monkeypatch):
    result, captured = _run(tmp_path, monkeypatch, "liquidity-claim", {"rewards_pending": "soon"})

    assert result.exit_code == 0, result.output
    tx = captured.get("tx") or {}
    assert tx.get("type") == "LIQUIDITY_CLAIM"


def test_unstake_unaffected_by_zero_rewards(tmp_path, monkeypatch):
    """The claim check must not leak into liquidity-unstake — a stake
    with nothing to claim can still withdraw its principal."""
    result, captured = _run(tmp_path, monkeypatch, "liquidity-unstake", {"rewards_pending": 0})

    assert result.exit_code == 0, result.output
    tx = captured.get("tx") or {}
    assert tx.get("type") == "LIQUIDITY_WITHDRAW"
