"""#4393 pins: ``ai refund-sweep`` must only refund jobs whose ZK gate failed.

The sweep used to refund every escrowed completed job whose ``zk_status``
was not ``"verified"`` — including ``"not_required"`` and a missing field,
which the coordinator (``payments_helpers``) and this CLI's own submit path
(``_ZK_CORRECT_STATUSES``) count as correct. Refunding those rows claws
back payments that were never in violation.
"""

from __future__ import annotations

from typing import Any

import pytest

from aitbc_cli.commands.ai import refunds as refunds_mod


class _FakeClient:
    def __init__(self):
        self.posts: list[tuple[str, dict]] = []

    def post(self, path: str, json=None, **kw):
        self.posts.append((path, json or {}))
        return {"status": "refunded"}


def _job(**over) -> dict[str, Any]:
    base = {
        "job_id": "job-1",
        "payment_id": "pay-1",
        "payment_status": "escrowed",
        "zk_status": "failed",
    }
    base.update(over)
    return base


def _sweep(job: dict[str, Any]) -> tuple[_FakeClient, dict[str, int]]:
    client = _FakeClient()
    counts = {"candidates": 0, "refunded": 0, "failed": 0}
    refunds_mod._sweep_job(client, job, "test", dry_run=False, counts=counts)
    return client, counts


@pytest.mark.parametrize("zk_status", ["verified", "not_required"])
def test_correct_zk_statuses_are_never_refunded(zk_status):
    client, counts = _sweep(_job(zk_status=zk_status))
    assert client.posts == []
    assert counts["candidates"] == 0


@pytest.mark.parametrize("zk_status", [None, ""])
def test_missing_zk_status_is_never_refunded(zk_status):
    """A row without zk_status was never gated — not a failed gate."""
    job = _job()
    if zk_status is None:
        del job["zk_status"]
    else:
        job["zk_status"] = zk_status
    client, counts = _sweep(job)
    assert client.posts == []
    assert counts["candidates"] == 0


@pytest.mark.parametrize("zk_status", ["failed", "pending", "rejected", "unknown"])
def test_failed_zk_gate_still_refunds(zk_status):
    client, counts = _sweep(_job(zk_status=zk_status))
    assert len(client.posts) == 1
    assert client.posts[0][0] == "/v1/payments/pay-1/refund"
    assert counts["refunded"] == 1


def test_unescrowed_payment_is_never_a_candidate():
    client, counts = _sweep(_job(payment_status="released", zk_status="failed"))
    assert client.posts == []
    assert counts["candidates"] == 0
