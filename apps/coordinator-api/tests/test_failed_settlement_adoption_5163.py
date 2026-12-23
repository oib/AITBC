"""Pins for #5163 — a release that seals after a long chain standstill stays
settlement_failed forever.

#5099 bounded the wait: past ``max_release_425_seconds`` (6h) the deferral
stops restoring the attempt budget, and twenty sweeps close the row as
settlement_failed. That reasoning assumes the mempool TTL — a transaction
unsealed for six hours is dropped, not slow. During a chain standstill it is
neither: nothing seals because there are no blocks. When blocks return the
release seals, the provider is paid on chain — and the row contradicts the
chain in both directions (settlement_failed, no hash) forever.

Done when: the 7h case ends as ``released`` with the hash. The mechanism is
chain-truth adoption in the settlement reconciler: a settlement_failed row
behind which exactly one sealed ESCROW_RELEASE exists is adopted to
``released`` with that hash — whatever the cause of the divergence, the
record must mirror the chain.
"""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from coordinator_api.contexts.payments.services.settlement_reconciler import (
    SettlementReconciler,
)


def _failed_payment(job_id="job-1", meta=None):
    return SimpleNamespace(
        id="pay-1",
        job_id=job_id,
        status="settlement_failed",
        transaction_hash=None,
        meta_data=meta or {},
        released_at=None,
        updated_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=8),
    )


@contextmanager
def _factory(payments, jobs=None):
    session = MagicMock()
    session.execute.return_value.scalars.return_value.all.return_value = payments
    jobs = jobs or {}
    session.get.side_effect = lambda model, pk: jobs.get(pk)
    yield session


class _FakeResp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else []

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None):
        self.calls.append((url, params))
        tx_type = (params or {}).get("transaction_type")
        if tx_type and "/rpc/transactions" in url:
            # #5183: the scan now probes both settlement types, so the mock
            # chain must answer type-aware like the real one — rows keyed by
            # type name, a missing key is a verifiable empty answer.
            outcome = self.routes.get(tx_type, _FakeResp(200, []))
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        for needle, outcome in self.routes.items():
            if needle in url:
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
        return _FakeResp(404)


def _patch_rpc_and_client(routes):
    client = _FakeClient(routes)
    settings = SimpleNamespace(blockchain_rpc_url="http://rpc.test")
    return (
        patch("coordinator_api.contexts.payments.services.payments.settings", settings),
        patch("coordinator_api.contexts.payments.services.settlement_reconciler.httpx.AsyncClient", return_value=client),
        client,
    )


def _sealed(tx_hash, job_id="job-1", height=42):
    return {"transaction_hash": tx_hash, "status": "confirmed", "block_height": height, "job_id": job_id}


@pytest.mark.asyncio
async def test_the_seven_hour_case_ends_released_with_the_hash():
    """The auditor's done-when: the chain proves the provider was paid, so the
    row becomes released carrying the sealed hash, with correction evidence."""
    payment = _failed_payment()
    job = SimpleNamespace(id="job-1", payment_status="settlement_failed")
    reconciler = SettlementReconciler(session_factory=lambda: _factory([payment], {"job-1": job}))
    p1, p2, _ = _patch_rpc_and_client({"ESCROW_RELEASE": _FakeResp(200, [_sealed("0xsealedrelease")])})
    with p1, p2:
        counts = await reconciler._audit_failed_settlements()

    assert payment.status == "released"
    assert payment.transaction_hash == "0xsealedrelease"
    assert job.payment_status == "released"
    evidence = payment.meta_data.get("settlement_failed_release_adopted")
    assert evidence and evidence["hash"] == "0xsealedrelease"
    assert counts["sf_adopted_released"] == 1


@pytest.mark.asyncio
async def test_no_sealed_release_stays_failed():
    """Verifiable absence: the release never landed — the row correctly stays
    settlement_failed (the money did not move); only the audit stamp moves."""
    payment = _failed_payment()
    reconciler = SettlementReconciler(session_factory=lambda: _factory([payment]))
    p1, p2, _ = _patch_rpc_and_client({"ESCROW_RELEASE": _FakeResp(200, [])})
    with p1, p2:
        counts = await reconciler._audit_failed_settlements()

    assert payment.status == "settlement_failed"
    assert payment.transaction_hash is None
    assert counts["sf_adopted_released"] == 0
    assert payment.meta_data.get("sf_chain_audit_at"), "a verified-absent row is stamped so the cadence holds"


@pytest.mark.asyncio
async def test_multiple_sealed_releases_never_guesses():
    """Two sealed releases is genuinely ambiguous — adopt neither, loudly."""
    payment = _failed_payment()
    reconciler = SettlementReconciler(session_factory=lambda: _factory([payment]))
    p1, p2, _ = _patch_rpc_and_client({"ESCROW_RELEASE": _FakeResp(200, [_sealed("0xaaa"), _sealed("0xbbb")])})
    with p1, p2:
        counts = await reconciler._audit_failed_settlements()

    assert payment.status == "settlement_failed"
    assert payment.transaction_hash is None
    assert counts["sf_ambiguous"] == 1


@pytest.mark.asyncio
async def test_unreachable_chain_leaves_the_row_untouched():
    """An unverifiable chain answer stamps nothing — the row is retried next
    cadence rather than frozen by a transient outage."""
    payment = _failed_payment()
    reconciler = SettlementReconciler(session_factory=lambda: _factory([payment]))
    p1, p2, _ = _patch_rpc_and_client({"ESCROW_RELEASE": _FakeResp(503)})
    with p1, p2:
        counts = await reconciler._audit_failed_settlements()

    assert payment.status == "settlement_failed"
    assert not payment.meta_data.get("sf_chain_audit_at")
    assert counts["sf_unreachable"] == 1


@pytest.mark.asyncio
async def test_a_pending_mempool_view_is_not_adoption_evidence():
    """A mempool-pending release is not a sealed one — same seal standard as
    the hash audit (#3016/#3034): confirmed with a block height or it proves
    nothing."""
    payment = _failed_payment()
    reconciler = SettlementReconciler(session_factory=lambda: _factory([payment]))
    p1, p2, _ = _patch_rpc_and_client(
        {"ESCROW_RELEASE": _FakeResp(200, [{"transaction_hash": "0xpending", "status": "confirmed", "block_height": None}])}
    )
    with p1, p2:
        counts = await reconciler._audit_failed_settlements()

    assert payment.status == "settlement_failed"
    assert counts["sf_adopted_released"] == 0
