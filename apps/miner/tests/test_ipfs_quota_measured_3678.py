"""Pins for #3678: the sweeper's per-buyer quota must sum MEASURED pin sizes.

Before the fix, ``_pin_active_jobs`` built ``usage_by_buyer`` from the
buyers' declared ``payload.size`` — a buyer declaring ``size: 0`` on several
rentals got each one hosted up to the full quota in the same sweep (the
repro pinned 180 MB against a 100 MB quota), and pins already held in
sweeper state were never counted at all.
"""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import ipfs_pinning_sweeper
import pytest

PROVIDER = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
BUYER = "0xBuyer"
QUOTA_MB = 100
QUOTA_BYTES = QUOTA_MB * 1024 * 1024

CID_A = "QmDeclaredZeroJobA"
CID_B = "QmDeclaredZeroJobB"
CID_OLD = "QmAlreadyHeldPin"


def _job(job_id: str, cid: str, state: str = "RUNNING", declared_size: int = 0, buyer: str = BUYER):
    return {
        "job_id": job_id,
        "state": state,
        "service_type": "ipfs",
        "buyer_address": buyer,
        "payload": {"cid": cid, "size": declared_size},
        "constraints": {"disk_quota_mb": QUOTA_MB},
    }


def _resp(json_data=None, status=200, text=None):
    r = Mock()
    r.status_code = status
    r.json.return_value = json_data if json_data is not None else {}
    r.text = text if text is not None else (json.dumps(json_data) if json_data is not None else "")
    r.iter_content = lambda *a, **k: iter([b""])
    r.close = Mock()
    r.raise_for_status = Mock()
    if status >= 400:
        import requests

        r.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}")
    return r


def _jobs_response(jobs):
    by_id = {str(j.get("job_id") or j.get("id")): j for j in jobs}

    def fake_get(url, **kwargs):
        if "/v1/market/jobs/" in url:
            job_id = url.rsplit("/", 1)[-1]
            job = by_id.get(job_id)
            if job is None:
                return _resp({}, status=404)
            return _resp(job)
        params = kwargs.get("params", {})
        try:
            offset = int(params.get("offset", 0) or 0)
            limit = int(params.get("limit", 500) or 500)
        except (TypeError, ValueError):
            offset, limit = 0, 500
        return _resp(jobs[offset : offset + limit])

    return fake_get


@pytest.fixture()
def sweeper(monkeypatch):
    monkeypatch.setattr(ipfs_pinning_sweeper, "IPFS_API_URL", "http://127.0.0.1:5002")
    monkeypatch.delenv("IPFS_HOSTING_ENABLED", raising=False)
    monkeypatch.setattr(
        ipfs_pinning_sweeper,
        "_signed_request_params",
        lambda address, route, binding=None: {
            "signer_address": address,
            "chain_id": "test-chain",
            "issued_at": 1,
            "signature": "sig",
        },
    )


def _sweep_with_sizes(state_path: Path, jobs: list, sizes: dict[str, int]):
    """Run one sweep; dag/stat reports ``sizes[cid]`` bytes per CID."""

    def fake_post(url, **kwargs):
        if "/v1/market/jobs/" in url and url.endswith("/pin-confirm"):
            return _resp({})
        if url.endswith("/api/v0/id"):
            return _resp({"ID": "peer"})
        if url.endswith("/api/v0/dag/stat"):
            cid = (kwargs.get("params") or {}).get("arg", "")
            return _resp(text=f'{{"TotalSize": {sizes.get(cid, 0)}}}')
        return _resp({})

    with (
        patch.object(ipfs_pinning_sweeper.requests, "get", side_effect=_jobs_response(jobs)),
        patch.object(ipfs_pinning_sweeper.requests, "post", side_effect=fake_post),
    ):
        return ipfs_pinning_sweeper.sweep_once(PROVIDER, state_path)


@pytest.mark.unit
def test_declared_zero_jobs_share_measured_quota(tmp_path, sweeper):
    """The audit repro: two declared-0 rentals must not each get the full quota."""
    state_path = tmp_path / "ipfs-pinning.json"
    sixty_mb = 60 * 1024 * 1024
    jobs = [_job("job-a", CID_A), _job("job-b", CID_B)]

    result = _sweep_with_sizes(state_path, jobs, {CID_A: sixty_mb, CID_B: sixty_mb})

    # 60 + 60 = 120 MB > 100 MB quota: the second pin must be reclaimed.
    assert result["pinned"] == 1
    assert result["skipped_quota"] == 1
    state = json.loads(state_path.read_text())
    assert "job-a" in state
    assert "job-b" not in state
    assert state["job-a"]["buyer"] == BUYER


@pytest.mark.unit
def test_held_measured_pins_count_toward_quota(tmp_path, sweeper):
    """Pins already held in sweeper state count by their MEASURED size."""
    state_path = tmp_path / "ipfs-pinning.json"
    ninety_mb = 90 * 1024 * 1024
    thirty_mb = 30 * 1024 * 1024
    state_path.write_text(
        json.dumps(
            {
                "job-old": {
                    "cid": CID_OLD,
                    "size": ninety_mb,
                    "buyer": BUYER,
                    "pinned_at": "2026-01-01T00:00:00+00:00",
                }
            }
        )
    )
    jobs = [_job("job-old", CID_OLD), _job("job-new", CID_A)]

    result = _sweep_with_sizes(state_path, jobs, {CID_A: thirty_mb})

    # 90 MB already held + 30 MB new = 120 MB > 100 MB quota.
    assert result["skipped_quota"] == 1
    assert result["pinned"] == 0
    state = json.loads(state_path.read_text())
    assert "job-new" not in state
    assert "job-old" in state
