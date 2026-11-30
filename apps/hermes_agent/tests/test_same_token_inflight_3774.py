"""Pin for AUDIT-HE-SAME-TOKEN-SECOND-RUN-SETTLES-FIRST-1 (#3774).

One paid job token could drive several concurrent /run calls — the
semaphore only caps total parallelism. Whichever run finished first
posted the final billing report and settled the escrow at that run's
minutes while the longer runs still delivered output unbilled.

Desired behaviour: a second /run for a job_id with a run in flight gets
an immediate 429 (the ollama_gate pattern); the marker is released when
the run ends so a later call on the same job is not blocked forever;
different job_ids never block each other. These FAIL on unfixed main,
where no per-job tracking exists.
"""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

_spec = importlib.util.spec_from_file_location("aitbc_hermes_main_inflight", Path(__file__).resolve().parents[1] / "main.py")
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main_inflight"] = hermes
_spec.loader.exec_module(hermes)


def _patch_hermes(monkeypatch: pytest.MonkeyPatch, fake: Path) -> None:
    monkeypatch.setattr(hermes, "_HERMES_PATH", str(fake))
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", str(fake))
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_MODEL", "test-model")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_PROVIDER", "test-provider")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_TOOLSETS", "core")
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_MODELS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_PROVIDERS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_TOOLSETS", [])
    monkeypatch.setattr(hermes, "report_request_billing", AsyncMock(return_value=True))
    inflight = getattr(hermes, "_inflight_jobs", None)
    if inflight is not None:
        inflight.clear()


def _fake_hermes(tmp_path: Path, sleep_s: float = 0.4) -> Path:
    fake = tmp_path / "fake-hermes"
    fake.write_text(f'#!/bin/sh\nsleep {sleep_s}\necho "hermes done"\n')
    fake.chmod(0o755)
    return fake


def _raw_request(job_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        headers={
            "X-Access-Key": "k",
            "X-Access-Secret": "s",
            "X-Job-Id": job_id,
        }
    )


def _job(job_id: str) -> dict:
    return {"job_id": job_id, "provider_address": "0xprovider"}


@pytest.mark.asyncio
async def test_second_run_same_job_gets_429(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_hermes(monkeypatch, _fake_hermes(tmp_path))
    req = hermes.HermesRunRequest(prompt="long job")

    first = asyncio.create_task(hermes.run_hermes(req, _raw_request("job-1"), _job("job-1"), None))
    await asyncio.sleep(0.1)  # let the first run acquire the slot and spawn

    with pytest.raises(HTTPException) as excinfo:
        await hermes.run_hermes(req, _raw_request("job-1"), _job("job-1"), None)
    assert excinfo.value.status_code == 429

    response = await first
    assert response.status_code == 200
    assert getattr(hermes, "_inflight_jobs", set()) == set()


@pytest.mark.asyncio
async def test_different_jobs_run_concurrently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_hermes(monkeypatch, _fake_hermes(tmp_path, sleep_s=0.2))
    req = hermes.HermesRunRequest(prompt="x")

    r1, r2 = await asyncio.gather(
        hermes.run_hermes(req, _raw_request("job-a"), _job("job-a"), None),
        hermes.run_hermes(req, _raw_request("job-b"), _job("job-b"), None),
    )
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert getattr(hermes, "_inflight_jobs", set()) == set()


@pytest.mark.asyncio
async def test_guard_releases_after_failed_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run that ends in an error must not pin the job_id forever."""
    _patch_hermes(monkeypatch, _fake_hermes(tmp_path, sleep_s=0.05))
    req = hermes.HermesRunRequest(prompt="x")

    # Force the inner run to fail fast: no hermes path -> 503 inside.
    monkeypatch.setattr(hermes, "_HERMES_PATH", None)
    with pytest.raises(HTTPException) as excinfo:
        await hermes.run_hermes(req, _raw_request("job-err"), _job("job-err"), None)
    assert excinfo.value.status_code == 503
    assert getattr(hermes, "_inflight_jobs", set()) == set()

    # And a subsequent call on the same job is not 429-blocked.
    (tmp_path / "b").mkdir(exist_ok=True)
    monkeypatch.setattr(hermes, "_HERMES_PATH", str(_fake_hermes(tmp_path / "b", sleep_s=0.01)))
    response = await hermes.run_hermes(req, _raw_request("job-err"), _job("job-err"), None)
    assert response.status_code == 200
