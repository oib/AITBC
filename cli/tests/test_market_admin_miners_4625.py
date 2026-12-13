"""CLI: market admin miners — coordinator Miner.id discovery (#4625)."""

from __future__ import annotations

from click.testing import CliRunner

from aitbc_cli.core.main import cli


def test_market_admin_miners_lists_miner_ids(monkeypatch):
    calls: list[str] = []

    class _Client:
        def get(self, path, **kw):
            calls.append(path)
            return {
                "items": [
                    {
                        "miner_id": "aitbc-test-shop-miner",
                        "status": "ONLINE",
                        "region": "test",
                        "inflight": 0,
                        "concurrency": 1,
                        "jobs_completed": 3,
                        "last_heartbeat": "2026-12-13T00:00:00+00:00",
                    }
                ]
            }

        def close(self):
            pass

    monkeypatch.setattr(
        "aitbc_cli.commands.market.admin._admin_client",
        lambda ctx: _Client(),
    )
    result = CliRunner().invoke(cli, ["--output", "json", "market", "admin", "miners"])
    assert result.exit_code == 0, result.output
    assert calls == ["/v1/admin/miners"]
    assert "aitbc-test-shop-miner" in result.output
