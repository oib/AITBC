"""#4743: `trade settle`/`trade refund` on an escrow-less trade must surface
the #2385 retirement message — not "lock escrow first", which points the
user at the retired lock-escrow command.
"""

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.trade as trade_mod
from aitbc_cli.commands.trade import trade


class _NoEscrowClient:
    """Trading-service stub: the trade exists but carries no escrow_id."""

    def get(self, path, params=None):
        return {"id": "trade-1", "source_chain": "aitbc-test-1", "dest_chain": "aitbc-test-island-1"}

    def close(self):
        pass


@pytest.fixture
def runner():
    return CliRunner()


@pytest.mark.parametrize(
    "args",
    [
        ["settle", "--trade-id", "trade-1", "--secret", "s3cr3t", "--api-key", "test-key"],
        ["refund", "--trade-id", "trade-1", "--api-key", "test-key"],
    ],
)
def test_settle_refund_no_escrow_shows_retired(runner, monkeypatch, args):
    monkeypatch.setattr(trade_mod, "_get_client", lambda *a, **kw: _NoEscrowClient())
    result = runner.invoke(trade, args)
    assert result.exit_code != 0
    assert "Settlement is retired" in result.output
    assert "lock escrow first" not in result.output
