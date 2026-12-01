"""#3463 pins: AUDIT-AC-CORE-CONSENSUS-DB-AT-IMPORT-1.

The consensus singleton opened the DB at import time and a failed hydrate
dropped the store for the process lifetime. Now:

- construction never touches the DB — hydration is deferred to lifespan
  (``ensure_hydrated``) or the first consensus call;
- a failed hydrate keeps the store and retries on the next access instead
  of silently going in-memory forever;
- writes are gated until a successful hydrate so an empty cache cannot
  overwrite good persisted rows;
- ``/health`` surfaces a degraded store via ``persistence_degraded``.
"""

from __future__ import annotations


from agent_app.consensus.distributed_consensus import DistributedConsensus


class _FakeStore:
    """Minimal ConsensusStore stand-in that records calls and can be told to fail."""

    def __init__(self, fail_loads: int = 0):
        self.calls: list[str] = []
        self._fail_loads = fail_loads
        self.nodes: dict = {}

    def load_all(self):
        self.calls.append("load_all")
        if self._fail_loads > 0:
            self._fail_loads -= 1
            raise OSError("db down")
        return {"nodes": [], "proposals": [], "history": [], "algorithm": None}

    def upsert_node(self, node):
        self.calls.append("upsert_node")
        self.nodes[node.node_id] = node

    def upsert_proposal(self, proposal):
        self.calls.append("upsert_proposal")

    def delete_proposal(self, proposal_id):
        self.calls.append("delete_proposal")

    def append_history(self, record):
        self.calls.append("append_history")

    def set_algorithm(self, algorithm):
        self.calls.append("set_algorithm")


def _node(node_id: str) -> dict:
    return {"node_id": node_id, "endpoint": f"http://{node_id}:9000"}


class TestLazyHydration:
    def test_construction_does_not_touch_db(self):
        store = _FakeStore()
        DistributedConsensus(store=store)
        # Unfixed: __init__ hydrated eagerly → load_all already called.
        assert store.calls == []

    def test_ensure_hydrated_loads_state_once(self):
        store = _FakeStore()
        instance = DistributedConsensus(store=store)

        instance.ensure_hydrated()
        instance.ensure_hydrated()

        assert store.calls == ["load_all"]
        assert instance._hydrated is True

    def test_first_public_call_hydrates_lazily(self):
        store = _FakeStore()
        instance = DistributedConsensus(store=store)

        instance.register_node(_node("n1"))

        assert "load_all" in store.calls
        assert "upsert_node" in store.calls


class TestFailedHydrateRetries:
    def test_failed_hydrate_keeps_store_and_retries(self):
        store = _FakeStore(fail_loads=1)
        instance = DistributedConsensus(store=store)

        instance.ensure_hydrated()
        # Unfixed dropped self._store here — persistence was gone for good.
        assert instance._store is store
        assert instance.persistence_degraded is True
        assert "upsert_node" not in store.calls

        # DB recovers — the next access retries and persistence resumes.
        instance.ensure_hydrated()
        assert instance._hydrated is True
        assert instance.persistence_degraded is False

        instance.register_node(_node("n1"))
        assert "upsert_node" in store.calls

    def test_persistence_degraded_flag(self):
        store = _FakeStore(fail_loads=1)
        instance = DistributedConsensus(store=store)
        assert instance.persistence_degraded is False  # pending, not failed

        instance.ensure_hydrated()
        assert instance.persistence_degraded is True

        store._fail_loads = 0
        instance.ensure_hydrated()
        assert instance.persistence_degraded is False

    def test_storeless_instance_never_degraded(self):
        instance = DistributedConsensus()
        assert instance.persistence_degraded is False
        instance.ensure_hydrated()  # no-op


class TestHealthSurfacing:
    def test_consensus_store_detail_reports_degraded(self, monkeypatch):
        from agent_app.consensus import distributed_consensus as dc_mod
        from agent_app.routers.health import _consensus_store_detail

        monkeypatch.setattr(dc_mod.distributed_consensus, "_hydrated", False)
        monkeypatch.setattr(dc_mod.distributed_consensus, "_hydrate_failed", True)
        monkeypatch.setattr(dc_mod.distributed_consensus, "_store", object())

        detail = _consensus_store_detail()
        assert detail is not None
        assert detail["status"] == "degraded"

    def test_consensus_store_detail_none_when_healthy(self, monkeypatch):
        from agent_app.consensus import distributed_consensus as dc_mod
        from agent_app.routers.health import _consensus_store_detail

        monkeypatch.setattr(dc_mod.distributed_consensus, "_hydrated", True)
        monkeypatch.setattr(dc_mod.distributed_consensus, "_hydrate_failed", False)

        assert _consensus_store_detail() is None
