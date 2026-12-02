"""#3858: the unfetchable-fetch sampler registry is bounded (MEM-UNAVAIL-SAMPLERS-1).

``unfetchable_persists`` spawns one ``_FetchSampler`` task per distinct
(chain, height, hash-set) key and the task polls ``locate_voted_block``
forever — only the test-only ``reset_observation_indices`` ever stopped
them. Dormant behind ``vote_journal_justification_enabled`` today, but it
had to be bounded before the flag flips. ``_FETCH_SAMPLER_MAX`` caps the
registry (same convention as ``_PROBE_BOOKKEEPING_MAX``); overflow evicts
the dead/stale-then-oldest sampler.

Pins:

* creating more distinct keys than the cap keeps ``_FETCH_SAMPLERS`` at
  the cap and cancels the evicted sampler's task;
* keys within the cap are unaffected — the same (chain, height, hashes)
  still shares one sampler and keeps sampling.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from aitbc_chain.consensus import unavail
from aitbc_chain.consensus.unavail import unfetchable_persists

from . import test_unavail_justification_1281 as base

_env = base._env
CHAIN, H = base.CHAIN, base.H


class TestFetchSamplerBound:
    @pytest.mark.asyncio
    async def test_registry_stays_bounded_and_evicts(self, monkeypatch):
        monkeypatch.setattr(unavail, "locate_voted_block", AsyncMock(return_value=None))
        # raising=False: on the unfixed code the cap does not exist and the
        # registry grows past it — the size assertion below is the pin.
        monkeypatch.setattr(unavail, "_FETCH_SAMPLER_MAX", 3, raising=False)
        await unavail.reset_observation_indices()
        created = []
        for height in range(100, 110):
            await unfetchable_persists(CHAIN, height, [H], block=False)
            sampler = unavail._FETCH_SAMPLERS.get((CHAIN, height, H))
            if sampler is not None:
                created.append(sampler)
        await asyncio.sleep(0)  # let cancelled sampler tasks finish unwinding
        try:
            assert len(unavail._FETCH_SAMPLERS) <= 3
            # Every sampler that was created but is no longer registered
            # must have been cancelled by the eviction path.
            live_keys = set(unavail._FETCH_SAMPLERS)
            for sampler in created:
                key = (sampler.chain_id, sampler.height, ",".join(sampler.hashes))
                if key not in live_keys:
                    assert sampler._stopped
                    assert sampler.task is not None and sampler.task.done()
        finally:
            await unavail.reset_observation_indices()

    @pytest.mark.asyncio
    async def test_within_cap_behavior_unchanged(self, monkeypatch):
        """Below the cap nothing is evicted: same key shares one sampler."""
        locate = AsyncMock(return_value=None)
        monkeypatch.setattr(unavail, "locate_voted_block", locate)
        monkeypatch.setattr(unavail, "_FETCH_SAMPLER_MAX", 8)
        await unavail.reset_observation_indices()
        try:
            await unfetchable_persists(CHAIN, 100, [H], block=False)
            await unfetchable_persists(CHAIN, 100, [H], block=False)
            assert len(unavail._FETCH_SAMPLERS) == 1
            sampler = unavail._FETCH_SAMPLERS[(CHAIN, 100, H)]
            assert not sampler._stopped and sampler.task is not None and not sampler.task.done()
            await asyncio.sleep(0.05)
            assert locate.await_count >= 1
        finally:
            await unavail.reset_observation_indices()
