"""#4966: ``aitbc liquidity build-deposit`` must refuse out-of-contract
``--lock-days``/``--pool-id`` before the build POST, mirroring the chain's
v31/v32 gates (same two-layer pattern as #4963's amount check).
"""

from __future__ import annotations

from unittest.mock import patch

from click.testing import CliRunner

from aitbc_cli.commands.liquidity import build_deposit


def _invoke(*extra: str):
    return CliRunner().invoke(
        build_deposit,
        ["--address", "0xAbc", "--amount", "1", *extra],
        obj={"output_format": "json"},
    )


def test_lock_days_negative_refuses_before_post():
    with patch("aitbc_cli.commands.liquidity.AITBCHTTPClient") as cls:
        result = _invoke("--lock-days", "-1")
    assert result.exit_code != 0
    assert "between 0 and 36500" in result.output
    cls.assert_not_called()


def test_lock_days_above_chain_bound_refuses_before_post():
    with patch("aitbc_cli.commands.liquidity.AITBCHTTPClient") as cls:
        result = _invoke("--lock-days", "36501")
    assert result.exit_code != 0
    assert "between 0 and 36500" in result.output
    cls.assert_not_called()


def test_empty_pool_id_refuses_before_post():
    with patch("aitbc_cli.commands.liquidity.AITBCHTTPClient") as cls:
        result = _invoke("--pool-id", "")
    assert result.exit_code != 0
    assert "non-empty" in result.output
    cls.assert_not_called()


def test_valid_lock_days_and_pool_id_still_post():
    payload = {"success": True, "transaction": {"type": "LIQUIDITY_DEPOSIT"}}
    with patch("aitbc_cli.commands.liquidity.AITBCHTTPClient") as cls:
        cls.return_value.post.return_value = payload
        result = _invoke("--lock-days", "30", "--pool-id", "alpha")
    assert result.exit_code == 0, result.output
    body = cls.return_value.post.call_args.kwargs["json"]
    assert body["lock_days"] == 30
    assert body["pool_id"] == "alpha"
