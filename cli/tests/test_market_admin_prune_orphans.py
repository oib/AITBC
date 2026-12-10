"""CLI: market admin prune-orphan-payments."""

from __future__ import annotations

from click.testing import CliRunner

from aitbc_cli.core.main import cli


def test_prune_orphan_payments_dry_run_posts_admin_route(monkeypatch):
    calls: list[tuple[str, dict]] = []

    class _Client:
        def post(self, path, json=None, **kw):
            calls.append((path, json or {}))
            return {
                "dry_run": True,
                "scanned_jobs": 1,
                "would_mark": 1,
                "actions": [
                    {
                        "job_id": "job-a",
                        "payment_id": "stale-pay",
                        "old_status": "escrowed",
                        "new_status": "failed",
                        "canonical_payment_id": "live-pay",
                        "chain_state": "released",
                        "reason": "displaced_sibling_marked_failed",
                    }
                ],
                "skipped": [],
            }

        def close(self):
            pass

    monkeypatch.setattr(
        "aitbc_cli.commands.market.admin._admin_client",
        lambda ctx: _Client(),
    )
    result = CliRunner().invoke(
        cli,
        ["market", "admin", "prune-orphan-payments", "--job-id", "job-a", "--output", "json"],
    )
    assert result.exit_code == 0, result.output
    assert calls[0][0] == "/v1/admin/payments/prune-orphans"
    assert calls[0][1]["execute"] is False
    assert calls[0][1]["job_ids"] == ["job-a"]


def test_prune_requires_job_or_all():
    result = CliRunner().invoke(cli, ["market", "admin", "prune-orphan-payments"])
    assert result.exit_code != 0
    assert "--job-id" in result.output or "job-id" in result.output.lower()
