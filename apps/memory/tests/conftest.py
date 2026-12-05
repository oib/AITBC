"""Shared fixtures for the memory service suite."""

import pytest

from memory_app import api as api_module
from memory_app.config import settings
from memory_app.service import MemoryStore


@pytest.fixture(autouse=True)
def _fresh_api_store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    """#4090: every test gets a fresh process store.

    The API handlers resolve ``api_module.store`` at call time, so
    swapping the module attribute isolates each test — the name-based
    cleanup helpers the suite used to carry (drop every cid owned by
    ``<prefix>-*`` before/after each test) are gone. Unit tests that
    construct their own ``MemoryStore`` are unaffected.
    """
    store = MemoryStore()
    monkeypatch.setattr(api_module, "store", store)
    return store


@pytest.fixture(autouse=True)
def _open_mode_opt_in(monkeypatch):
    """#3029: open mode now requires the explicit MEMORY_OPEN_MODE opt-in.

    Most of this suite exercises the unauthenticated single-tenant path;
    opt it in here so each test declares the posture via settings rather
    than depending on the old fail-open default. Tests that configure key
    material are unaffected — auth wins over open mode either way, and a
    pin that needs the gate closed monkeypatches the flag back to False.
    """
    monkeypatch.setattr(settings, "memory_open_mode", True)
    # #4080: the per-owner quota defaults to a quarter share of the store
    # bounds; the suite's byte-budget tests size caps for a single tenant,
    # so opt out here — quota tests set the share explicitly.
    monkeypatch.setattr(settings, "memory_owner_max_blob_share", 1.0)
    monkeypatch.setattr(settings, "memory_owner_max_byte_share", 1.0)
