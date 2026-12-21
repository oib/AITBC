"""#4963: ``aitbc liquidity build-deposit --amount 0`` must refuse before
the build POST (S99 leg 2). The CLI now aborts on non-positive amounts
client-side; the node route independently rejects them with 422.
"""

from __future__ import annotations

from unittest.mock import patch

from click.testing import CliRunner

from aitbc_cli.commands.liquidity import build_deposit


def _invoke(*extra: str):
    return CliRunner().invoke(
        build_deposit,
        ["--address", "0xAbc", "--lock-days", "0", *extra],
        obj={"output_format": "json"},
    )


def test_build_deposit_amount_zero_refuses_before_post():
    with patch("aitbc_cli.commands.liquidity.AITBCHTTPClient") as cls:
        result = _invoke("--amount", "0")
    assert result.exit_code != 0
    assert "must be positive" in result.output
    cls.assert_not_called()


def test_build_deposit_negative_amount_refuses_before_post():
    with patch("aitbc_cli.commands.liquidity.AITBCHTTPClient") as cls:
        result = _invoke("--amount", "-5")
    assert result.exit_code != 0
    assert "must be positive" in result.output
    cls.assert_not_called()


def test_build_deposit_positive_amount_still_posts():
    payload = {"success": True, "transaction": {"type": "LIQUIDITY_DEPOSIT", "amount": 36_000_000}}
    with patch("aitbc_cli.commands.liquidity.AITBCHTTPClient") as cls:
        cls.return_value.post.return_value = payload
        result = _invoke("--amount", "1")
    assert result.exit_code == 0, result.output
    body = cls.return_value.post.call_args.kwargs["json"]
    assert body["amount"] == 36_000_000
