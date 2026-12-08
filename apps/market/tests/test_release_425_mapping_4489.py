"""Pin for PLAY-MKT-RELEASE-425-AS-500-1 (#4489), post-fix contract.

When the chain refuses a fresh-lock escrow release with 425 'lock not yet
sealed', the market release endpoint must surface a retryable 425 with the
chain's detail and Retry-After hint — never an unhandled 500. The job and
payment rows stay untouched (nothing settled, nothing failed) so the retry
a minute later settles normally.

Green on the fix; FAILS pre-fix (the httpx.HTTPStatusError escapes as an
unhandled 500 through the error middleware).
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.services.market_service import EscrowReleaseNotYetSealed, MarketService
from market_service.storage import get_session_context

from .test_market_settle_party_sig import _payment_status, _seed_settle_job  # noqa: F401

pytestmark = pytest.mark.asyncio


def _chain_error(
    status: int, detail: str = "escrow lock not yet sealed", retry_after: str | None = "5"
) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://chain.test/rpc/escrow/x/release")
    headers = {"Retry-After": retry_after} if retry_after else {}
    response = httpx.Response(status, json={"detail": detail}, headers=headers, request=request)
    return httpx.HTTPStatusError(f"Client error {status}", request=request, response=response)


@pytest.fixture
def chain_release_425(monkeypatch: pytest.MonkeyPatch):
    """The chain answers every release with a fresh-lock 425."""
    from aitbc.market import BlockchainRPCClient

    async def _release(self, job_id: str, body: dict | None = None):
        raise _chain_error(425)

    monkeypatch.setattr(BlockchainRPCClient, "release_escrow", _release)


async def test_route_maps_chain_425_to_retryable_425(chain_release_425) -> None:
    from fastapi.testclient import TestClient
    from market_service.main import app

    job_id, _, _ = await _seed_settle_job()
    with TestClient(app) as client:
        r = client.post(f"/v1/market/jobs/{job_id}/release", json={})
    assert r.status_code == 425
    assert r.headers.get("Retry-After") == "5"
    body = r.json()
    assert body["retryable"] is True
    assert "lock not yet sealed" in body["error"]
    # Nothing settled, nothing failed — the retry path is intact.
    assert await _payment_status(job_id) == ("RUNNING", "escrowed")


async def test_service_raises_domain_error_with_detail_and_retry_after(chain_release_425) -> None:
    job_id, _, _ = await _seed_settle_job()
    async with get_session_context() as session:
        svc = MarketService(session)
        with pytest.raises(EscrowReleaseNotYetSealed) as excinfo:
            await svc.release_market_job_payment(job_id)
    assert "lock not yet sealed" in excinfo.value.detail
    assert excinfo.value.retry_after == "5"


async def test_non_425_chain_errors_are_not_mapped(chain_release_425, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 500 or other chain error must NOT be relabeled retryable-425."""
    from aitbc.market import BlockchainRPCClient

    async def _release_500(self, job_id: str, body: dict | None = None):
        raise _chain_error(500, detail="internal")

    monkeypatch.setattr(BlockchainRPCClient, "release_escrow", _release_500)
    job_id, _, _ = await _seed_settle_job()
    async with get_session_context() as session:
        svc = MarketService(session)
        with pytest.raises(httpx.HTTPStatusError):
            await svc.release_market_job_payment(job_id)


async def test_retry_after_missing_still_maps(chain_release_425, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 425 without the chain's Retry-After header still maps; the route
    falls back to a default hint."""
    from aitbc.market import BlockchainRPCClient
    from fastapi.testclient import TestClient
    from market_service.main import app

    async def _release(self, job_id: str, body: dict | None = None):
        raise _chain_error(425, retry_after=None)

    monkeypatch.setattr(BlockchainRPCClient, "release_escrow", _release)
    job_id, _, _ = await _seed_settle_job()
    with TestClient(app) as client:
        r = client.post(f"/v1/market/jobs/{job_id}/release", json={})
    assert r.status_code == 425
    assert r.headers.get("Retry-After") == "5"
