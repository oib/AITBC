"""#4881 — durable outbox when shared bridge ledger HTTP writes fail.

Pins the full recovery contract the validator required:

- parked writes survive a process restart (the outbox is a DB table, not
  memory) and replay idempotently;
- outage ordering: a status write parked behind its register delivers
  after the register, in created_at order;
- permanent rejections (4xx other than 404/408/429 — e.g. the monotonic
  status endpoint refusing an obsolete write) are classified and
  dead-lettered deliberately, never retried until TTL and dropped;
- attempts/TTL exhaustion archives to ``bridge_ledger_outbox_dead`` with
  payload + terminal reason — nothing is silently lost;
- operator recovery is deliberate: ``requeue_dead_letter`` requires
  ``confirm=True`` and the op is delivered only by the normal replay;
- ``reconcile_bridge_ledger`` is status/proof-aware across every known
  chain: a definitive ledger 404 re-parks the register, a ledger status
  behind the local row re-parks the monotonic writeback, a ledger ahead
  repairs the stale local row in place (#4954; ``failed`` stays a
  reported no-op so the source row remains refundable), and an
  unreachable ledger is never acted on;
- the pass is bounded (hard ``limit`` cap + wall-clock budget) and the
  replay honours a caller-supplied ``deadline``;
- runtime store opens are fail-closed: a missing ``chain.db`` raises
  ``ChainDbMissingError`` and is NEVER materialized (#408 guard);
- ``resolve_dead_letter`` is the deliberate write-off path — resolved
  rows stay for audit, stop counting toward ``dead_pending``, and refuse
  requeue.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import CrossChainSwap, CrossChainTransfer
from aitbc_chain.config import settings
from aitbc_chain.cross_chain import bridge_ledger
from aitbc_chain.cross_chain.bridge_ledger_outbox import (
    ensure_schema,
    enqueue,
    list_dead_letters,
    reconcile_bridge_ledger,
    requeue_dead_letter,
    resolve_dead_letter,
    retry_bridge_ledger_outbox,
)
from aitbc_chain.metadata import chain_metadata


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
    db_path = tmp_path / "chain.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)

    def _get_engine(chain_id: str = "", create_ok: bool = False, allow_foreign: bool = False):
        return engine

    import aitbc_chain.cross_chain.bridge_ledger_outbox as outbox_mod
    import aitbc_chain.database as db_mod

    monkeypatch.setattr(outbox_mod, "get_engine", _get_engine)
    monkeypatch.setattr(db_mod, "get_engine", _get_engine)
    monkeypatch.setattr(outbox_mod, "_SCHEMA_READY", False)
    ensure_schema()
    yield engine, db_path
    engine.dispose()


def _fake_response(payload: dict | None = None):
    class _R:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return payload if payload is not None else {}

    return _R()


def _ledger_get(transfer_row: dict | None = None, swap_row: dict | None = None):
    """Fake ``_request_status`` for reconcile GETs: 404 when the row is
    None, else a 200 carrying the ledger's ``{"transfer"|"swap": row}``."""

    def _fake(method, path, **kwargs):
        assert method == "GET"
        if "/swap/" in path:
            return (
                (_fake_response({"swap": swap_row}) if swap_row is not None else None),
                "ok" if swap_row is not None else "transient",
                "" if swap_row is not None else "http 404",
            )
        return (
            (_fake_response({"transfer": transfer_row}) if transfer_row is not None else None),
            "ok" if transfer_row is not None else "transient",
            "" if transfer_row is not None else "http 404",
        )

    return _fake


def _transient(*_a, **_k):
    return None, "transient", "connection refused"


def _outbox_rows(engine) -> list[tuple]:
    with Session(engine) as session:
        return session.execute(text("SELECT op, entity_id, attempts FROM bridge_ledger_outbox ORDER BY created_at")).all()


def _dead_rows(engine) -> list[tuple]:
    with Session(engine) as session:
        return session.execute(
            text("SELECT op, entity_id, terminal_reason FROM bridge_ledger_outbox_dead ORDER BY archived_at")
        ).all()


def _transfer(transfer_id: str = "0xoutbox1", status: str = "pending") -> CrossChainTransfer:
    return CrossChainTransfer(
        transfer_id=transfer_id,
        source_chain="bc-2",
        target_chain="island-1",
        sender="0xS",
        recipient="0xR",
        amount=1000,
        asset="native",
        status=status,
        source_tx_hash=transfer_id,
        lock_time=datetime(2026, 10, 1, tzinfo=UTC),
    )


def test_register_failure_enqueues_and_retry_delivers(ledger_env, monkeypatch):
    engine, _db_path = ledger_env
    calls: list[str] = []

    def _fake_status(method, path, **kwargs):
        calls.append(path)
        return (_fake_response(), "ok", "") if len(calls) > 1 else (None, "transient", "down")

    monkeypatch.setattr(bridge_ledger, "_request_status", _fake_status)
    assert bridge_ledger.register_transfer(_transfer()) is False

    with Session(engine) as session:
        row = session.execute(text("SELECT op, entity_id FROM bridge_ledger_outbox")).first()
    assert row is not None
    assert row[0] == "register_transfer"

    delivered = retry_bridge_ledger_outbox()
    assert delivered == 1
    assert _outbox_rows(engine) == []


def test_enqueue_is_idempotent_on_same_entity(ledger_env):
    engine, _db_path = ledger_env
    payload = {"transfer_id": "0xt1", "source_chain": "a", "target_chain": "b"}
    enqueue("register_transfer", "0xt1", payload, error="e1")
    enqueue("register_transfer", "0xt1", {**payload, "sender": "0xNEW"}, error="e2")
    assert len(_outbox_rows(engine)) == 1


def test_outbox_survives_restart(ledger_env, monkeypatch, tmp_path):
    """Restart persistence: a parked write is a DB row — a fresh engine on
    the same file still replays it (no in-memory loss)."""
    engine, db_path = ledger_env
    enqueue("register_transfer", "0xrestart1", {"transfer_id": "0xrestart1"}, error="down")
    engine.dispose()

    # Simulate restart: brand-new engine + schema flag on the same file.
    engine2 = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    import aitbc_chain.cross_chain.bridge_ledger_outbox as outbox_mod

    monkeypatch.setattr(outbox_mod, "get_engine", lambda *a, **k: engine2)
    monkeypatch.setattr(outbox_mod, "_SCHEMA_READY", False)
    ensure_schema()

    delivered_paths: list[str] = []

    def _ok(method, path, **kwargs):
        delivered_paths.append(path)
        return _fake_response(), "ok", ""

    monkeypatch.setattr(bridge_ledger, "_request_status", _ok)
    assert retry_bridge_ledger_outbox() == 1
    assert delivered_paths == ["/rpc/bridge/ledger/register"]
    engine2.dispose()


def test_outage_ordering_register_before_status(ledger_env, monkeypatch):
    """A status write parked while its register was still down delivers
    AFTER the register — created_at ordering keeps ledger state coherent."""
    engine, _db_path = ledger_env
    enqueue("register_transfer", "0xord1", {"transfer_id": "0xord1"}, error="down")
    # Status op parked one tick later (created_at orders it behind).
    time.sleep(0.01)
    enqueue(
        "write_status",
        "0xord1:confirmed:0xtx",
        {"transfer_id": "0xord1", "status": "confirmed", "target_tx_hash": "0xtx"},
        error="down",
    )

    order: list[str] = []

    def _record(method, path, **kwargs):
        order.append(path)
        return _fake_response(), "ok", ""

    monkeypatch.setattr(bridge_ledger, "_request_status", _record)
    assert retry_bridge_ledger_outbox() == 2
    assert order == [
        "/rpc/bridge/ledger/register",
        "/rpc/bridge/ledger/0xord1/status",
    ]


def test_permanent_rejection_dead_letters_immediately(ledger_env, monkeypatch):
    """A monotonic-status 400 is a semantic rejection — classified and
    surfaced in dead-letter on the FIRST replay, not retried to TTL."""
    engine, _db_path = ledger_env
    enqueue(
        "write_status",
        "0xperm1:pending:0xtx",
        {"transfer_id": "0xperm1", "status": "pending", "target_tx_hash": "0xtx"},
        error="down",
    )

    def _reject(method, path, **kwargs):
        return None, "permanent", "http 400"

    monkeypatch.setattr(bridge_ledger, "_request_status", _reject)
    assert retry_bridge_ledger_outbox() == 0
    assert _outbox_rows(engine) == []
    dead = _dead_rows(engine)
    assert len(dead) == 1
    assert dead[0][0] == "write_status"
    assert "rejected" in dead[0][2]

    # And it stays dead — the next pass never retries it.
    assert retry_bridge_ledger_outbox() == 0
    assert len(_dead_rows(engine)) == 1


def test_exhaustion_archives_not_drops(ledger_env, monkeypatch):
    """Attempts exhaustion moves the row to dead-letter with payload and
    terminal reason — the write is recoverable, never silently lost."""
    engine, _db_path = ledger_env
    enqueue("register_transfer", "0xexh1", {"transfer_id": "0xexh1", "amount": 5}, error="down")
    with Session(engine) as session:
        session.execute(text("UPDATE bridge_ledger_outbox SET attempts=25 WHERE entity_id='0xexh1'"))
        session.commit()

    monkeypatch.setattr(bridge_ledger, "_request_status", _transient)
    assert retry_bridge_ledger_outbox() == 0
    assert _outbox_rows(engine) == []
    dead = _dead_rows(engine)
    assert len(dead) == 1
    assert dead[0][2] == "max_attempts"

    listed = list_dead_letters()
    assert listed[0]["entity_id"] == "0xexh1"
    assert listed[0]["payload"]["amount"] == 5
    assert listed[0]["attempts"] >= 25


def test_operator_requeue_is_confirmed_and_replays(ledger_env, monkeypatch):
    """Deliberate recovery: dead-letter → confirm-gated requeue → outbox →
    normal replay delivers. No auto-admit anywhere in the path."""
    engine, _db_path = ledger_env
    enqueue("register_transfer", "0xrec1", {"transfer_id": "0xrec1"}, error="down")
    with Session(engine) as session:
        session.execute(text("UPDATE bridge_ledger_outbox SET attempts=25 WHERE entity_id='0xrec1'"))
        session.commit()
    monkeypatch.setattr(bridge_ledger, "_request_status", _transient)
    assert retry_bridge_ledger_outbox() == 0
    dead_id = list_dead_letters()[0]["id"]

    # Requeue without confirm is refused; the row stays dead.
    with pytest.raises(ValueError, match="confirm"):
        requeue_dead_letter(dead_id)
    assert len(_dead_rows(engine)) == 1

    # Unknown id is an error, not a silent create.
    with pytest.raises(KeyError):
        requeue_dead_letter(99999, confirm=True)

    # Confirmed requeue moves it back — but admits nothing by itself.
    result = requeue_dead_letter(dead_id, confirm=True)
    assert result["requeued"] is True
    assert result["terminal_reason"] == "max_attempts"
    assert _dead_rows(engine) == []
    assert len(_outbox_rows(engine)) == 1
    assert retry_bridge_ledger_outbox() == 0  # still failing — stays parked

    # Ledger recovers — make the backed-off row due, then normal replay delivers.
    with Session(engine) as session:
        session.execute(text("UPDATE bridge_ledger_outbox SET next_retry_at=0"))
        session.commit()
    monkeypatch.setattr(bridge_ledger, "_request_status", lambda *a, **k: (_fake_response(), "ok", ""))
    assert retry_bridge_ledger_outbox() == 1
    assert _outbox_rows(engine) == []


def test_reconcile_reparks_missing_and_skips_unreachable(ledger_env, monkeypatch):
    """Reconciliation: a definitive ledger 404 re-parks the register; an
    unreachable ledger reports drift without acting on a guess."""
    engine, _db_path = ledger_env
    record = _transfer("0xrecA")
    with Session(engine) as session:
        session.add(record)
        session.commit()

    def _ledger_404(method, path, **kwargs):
        return None, "transient", "http 404"

    monkeypatch.setattr(bridge_ledger, "_request_status", _ledger_404)
    report = reconcile_bridge_ledger()
    assert report["checked_transfers"] == 1
    assert report["reregistered"] == ["0xrecA"]
    ops = [r[0] for r in _outbox_rows(engine)]
    assert ops == ["register_transfer"]

    # Unreachable ledger: nothing re-registered, row counted.
    with Session(engine) as session:
        session.execute(text("DELETE FROM bridge_ledger_outbox"))
        session.commit()

    def _down(method, path, **kwargs):
        return None, "transient", "connection refused"

    monkeypatch.setattr(bridge_ledger, "_request_status", _down)
    report = reconcile_bridge_ledger()
    assert report["reregistered"] == []
    assert report["unreachable"] == 1
    assert report["ledger_reachable"] is False
    assert _outbox_rows(engine) == []


def test_reconcile_in_sync_row_is_a_noop(ledger_env, monkeypatch):
    """Equal rank + matching anchors → counted in_sync, nothing parked."""
    engine, _db_path = ledger_env
    record = _transfer("0xrecB", status="completed")
    record.target_tx_hash = "0xtxB"
    record.proof_hash = "0xproofB"
    with Session(engine) as session:
        session.add(record)
        session.commit()

    ledger_row = {
        "status": "completed",
        "target_tx_hash": "0xtxB",
        "proof_hash": "0xproofB",
        "confirm_time": None,
    }
    monkeypatch.setattr(bridge_ledger, "_request_status", _ledger_get(transfer_row=ledger_row))
    report = reconcile_bridge_ledger()
    assert report["in_sync"] == 1
    assert report["reregistered"] == []
    assert report["status_repaired"] == []
    assert _outbox_rows(engine) == []


def test_reconcile_repairs_status_drift(ledger_env, monkeypatch):
    """THE validator probe: local completed+proof, ledger still pending —
    existence is not sync. The monotonic write_status is re-parked with
    the local status and anchors."""
    engine, _db_path = ledger_env
    record = _transfer("0xdrift1", status="completed")
    record.target_tx_hash = "0xtxD"
    record.proof_hash = "0xproofD"
    with Session(engine) as session:
        session.add(record)
        session.commit()

    ledger_row = {"status": "pending", "target_tx_hash": None, "proof_hash": None, "confirm_time": None}
    monkeypatch.setattr(bridge_ledger, "_request_status", _ledger_get(transfer_row=ledger_row))
    report = reconcile_bridge_ledger()
    assert report["status_repaired"] == ["0xdrift1"]
    assert report["in_sync"] == 0
    rows = _outbox_rows(engine)
    assert [r[0] for r in rows] == ["write_status"]
    with Session(engine) as session:
        payload = session.execute(text("SELECT payload FROM bridge_ledger_outbox")).scalar_one()
    body = json.loads(payload)
    assert body["transfer_id"] == "0xdrift1"
    assert body["status"] == "completed"
    assert body["target_tx_hash"] == "0xtxD"
    assert body["proof_hash"] == "0xproofD"


def test_reconcile_backfills_missing_proof_anchors(ledger_env, monkeypatch):
    """Equal rank but the ledger row lacks the local proof anchors — the
    same-status write is an idempotent no-op on the ledger that still
    fills target_tx_hash/proof_hash, so re-parking repairs the drift."""
    engine, _db_path = ledger_env
    record = _transfer("0xanchor1", status="completed")
    record.target_tx_hash = "0xtxA"
    record.proof_hash = "0xproofA"
    with Session(engine) as session:
        session.add(record)
        session.commit()

    ledger_row = {"status": "completed", "target_tx_hash": "0xtxA", "proof_hash": None, "confirm_time": None}
    monkeypatch.setattr(bridge_ledger, "_request_status", _ledger_get(transfer_row=ledger_row))
    report = reconcile_bridge_ledger()
    assert report["status_repaired"] == ["0xanchor1"]
    assert [r[0] for r in _outbox_rows(engine)] == ["write_status"]


def test_reconcile_repairs_ledger_ahead_completed(ledger_env, monkeypatch):
    """#4954: ledger ahead of the local row means the local copy is a stale
    cache — reconcile repairs it in place from the ledger row so status
    reads and pending lists see the truth, reported
    ``local_status_repaired``."""
    engine, _db_path = ledger_env
    with Session(engine) as session:
        session.add(_transfer("0xahead1", status="pending"))
        session.commit()

    ledger_row = {
        "transfer_id": "0xahead1",
        "source_chain": "bc-2",
        "target_chain": "island-1",
        "status": "completed",
        "target_tx_hash": "0xtxL",
        "proof_hash": "0xpL",
        "confirm_time": "2026-12-15T10:05:00+00:00",
    }
    monkeypatch.setattr(bridge_ledger, "_request_status", _ledger_get(transfer_row=ledger_row))
    report = reconcile_bridge_ledger()
    assert report["local_status_repaired"] == ["0xahead1"]
    assert report["ledger_ahead"] == []
    assert report["status_repaired"] == []
    assert report["in_sync"] == 0
    assert _outbox_rows(engine) == []
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, "0xahead1")
        assert record.status == "completed"
        assert record.target_tx_hash == "0xtxL"
        assert record.proof_hash == "0xpL"
        assert record.confirm_time is not None


def test_reconcile_ledger_ahead_failed_stays_refundable(ledger_env, monkeypatch):
    """#4954: ledger ``failed`` is the target-side terminal 'release died'
    state — pulling it back would strand the source funds, so the row
    stays ``ledger_ahead`` and the local row keeps its refundable status."""
    engine, _db_path = ledger_env
    with Session(engine) as session:
        session.add(_transfer("0xfail1", status="pending"))
        session.commit()

    ledger_row = {
        "transfer_id": "0xfail1",
        "source_chain": "bc-2",
        "target_chain": "island-1",
        "status": "failed",
        "target_tx_hash": "0xtxF",
        "confirm_time": None,
    }
    monkeypatch.setattr(bridge_ledger, "_request_status", _ledger_get(transfer_row=ledger_row))
    report = reconcile_bridge_ledger()
    assert report["ledger_ahead"] == ["0xfail1"]
    assert report["local_status_repaired"] == []
    with Session(engine) as session:
        assert session.get(CrossChainTransfer, "0xfail1").status == "pending"


def test_reconcile_ledger_ahead_confirmed_mirrors_status(ledger_env, monkeypatch):
    """#4954: ledger ``confirmed`` (relayed, release in flight) pulls the
    local row to confirmed with its anchors — the refund path's
    confirmed-row gates then apply instead of pending-row time gates."""
    engine, _db_path = ledger_env
    with Session(engine) as session:
        session.add(_transfer("0aconf1", status="pending"))
        session.commit()

    ledger_row = {
        "transfer_id": "0aconf1",
        "source_chain": "bc-2",
        "target_chain": "island-1",
        "status": "confirmed",
        "target_tx_hash": "0xtxC",
        "proof_hash": "0xpC",
        "confirm_time": "2026-12-15T10:05:00+00:00",
    }
    monkeypatch.setattr(bridge_ledger, "_request_status", _ledger_get(transfer_row=ledger_row))
    report = reconcile_bridge_ledger()
    assert report["local_status_repaired"] == ["0aconf1"]
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, "0aconf1")
        assert record.status == "confirmed"
        assert record.target_tx_hash == "0xtxC"
        assert record.confirm_time is not None


def test_reconcile_ledger_ahead_identity_mismatch_not_repaired(ledger_env, monkeypatch):
    """#4954: a ledger row naming a different chain pair is not trusted —
    reported ``ledger_ahead``, local row untouched."""
    engine, _db_path = ledger_env
    with Session(engine) as session:
        session.add(_transfer("0amix1", status="pending"))
        session.commit()

    ledger_row = {
        "transfer_id": "0amix1",
        "source_chain": "bc-9",
        "target_chain": "island-9",
        "status": "completed",
        "target_tx_hash": "0xtxX",
        "confirm_time": None,
    }
    monkeypatch.setattr(bridge_ledger, "_request_status", _ledger_get(transfer_row=ledger_row))
    report = reconcile_bridge_ledger()
    assert report["ledger_ahead"] == ["0amix1"]
    assert report["local_status_repaired"] == []
    with Session(engine) as session:
        assert session.get(CrossChainTransfer, "0amix1").status == "pending"


def test_reconcile_swap_404_reparks_and_status_drift_reported(ledger_env, monkeypatch):
    """Swaps: a definitive 404 re-parks the register; a stored-status
    mismatch is REPORTED as swap_drift — there is no swap status writeback
    to repair, so drift is never actioned."""
    engine, _db_path = ledger_env
    swap_missing = CrossChainSwap(
        swap_id="0xswMissing",
        transfer_id="0xtrMissing",
        chain_id="chain-a",
        from_chain="chain-a",
        to_chain="chain-b",
        from_token="AIT",
        to_token="AIT",
        amount="1.0",
        amount_units=1,
        user_address="0xU",
        recipient="0xR",
        status="pending",
    )
    swap_drift = CrossChainSwap(
        swap_id="0xswDrift",
        transfer_id="0xtrDrift",
        chain_id="chain-a",
        from_chain="chain-a",
        to_chain="chain-b",
        from_token="AIT",
        to_token="AIT",
        amount="2.0",
        amount_units=2,
        user_address="0xU",
        recipient="0xR",
        status="completed",
    )
    with Session(engine) as session:
        session.add(swap_missing)
        session.add(swap_drift)
        session.commit()

    def _fake(method, path, **kwargs):
        if "0xswMissing" in path:
            return None, "transient", "http 404"
        return _fake_response({"swap": {"status": "pending"}}), "ok", ""

    monkeypatch.setattr(bridge_ledger, "_request_status", _fake)
    report = reconcile_bridge_ledger()
    assert "0xswMissing" in report["reregistered"]
    assert report["swap_drift"] == ["0xswDrift"]
    ops = sorted(r[1] for r in _outbox_rows(engine))
    assert ops == ["0xswMissing"]


def test_reconcile_covers_every_known_chain(ledger_env, monkeypatch, tmp_path):
    """Multi-chain coverage: intake writes through ``_session_for(source_chain)``
    so a row that lives ONLY in chain-b's store must still be reconciled —
    the default-chain-only read the validator probed is gone."""
    import aitbc_chain.cross_chain.bridge_ledger_outbox as outbox_mod

    engine_a = create_engine(f"sqlite:///{tmp_path / 'a.db'}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    engine_b = create_engine(f"sqlite:///{tmp_path / 'b.db'}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine_a)
    chain_metadata.create_all(engine_b)
    engines = {"chain-a": engine_a, "chain-b": engine_b, "": engine_a}

    def _routed(chain_id: str = "", **_kw):
        return engines.get(chain_id, engines[""])

    monkeypatch.setattr(outbox_mod, "get_engine", _routed)
    monkeypatch.setattr(outbox_mod, "_SCHEMA_READY", False)
    monkeypatch.setattr(settings, "chain_id", "chain-a")
    monkeypatch.setattr(settings, "supported_chains", "chain-a,chain-b")
    monkeypatch.setattr(settings, "bridge_supported_chains", "")
    ensure_schema()

    # The row exists ONLY in chain-b's store — chain-a is empty.
    with Session(engine_b) as session:
        session.add(_transfer("0xmc1", status="pending"))
        session.commit()

    monkeypatch.setattr(bridge_ledger, "_request_status", _ledger_get(transfer_row=None))
    report = reconcile_bridge_ledger()
    assert report["chains_checked"] == ["chain-a", "chain-b"]
    assert report["checked_transfers"] == 1
    assert report["reregistered"] == ["0xmc1"]
    # The re-park landed in the DEFAULT store's outbox (engine_a).
    with Session(engine_a) as session:
        parked = session.execute(text("SELECT op, entity_id FROM bridge_ledger_outbox")).all()
    assert parked == [("register_transfer", "0xmc1")]
    engine_a.dispose()
    engine_b.dispose()


def test_missing_chain_db_fails_closed_and_is_never_created(tmp_path, monkeypatch):
    """#408 runtime guard (the validator's probe): outbox paths must open
    the store with create_ok=False — a missing chain.db raises
    ChainDbMissingError and NO file is materialized. enqueue/retry degrade
    to a counted no-op; reconcile propagates so the route answers 503."""
    import aitbc_chain.config as config_mod
    import aitbc_chain.database as db_mod
    import aitbc_chain.cross_chain.bridge_ledger_outbox as outbox_mod
    from aitbc_chain.database import ChainDbMissingError

    monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(db_mod, "_default_chain_id", "ghost-4881")
    monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
    monkeypatch.setattr(outbox_mod, "_SCHEMA_READY", False)
    # Real get_engine — deliberately NOT patched.

    with pytest.raises(ChainDbMissingError):
        outbox_mod.ensure_schema()
    assert not (tmp_path / "data" / "ghost-4881" / "chain.db").exists()
    assert not (tmp_path / "data" / "ghost-4881").exists()

    # Park path: counted no-op, no raise, still no file.
    outbox_mod.enqueue("register_transfer", "0xghost", {"transfer_id": "0xghost"}, error="down")
    assert outbox_mod.retry_bridge_ledger_outbox() == 0
    assert not (tmp_path / "data" / "ghost-4881" / "chain.db").exists()

    # Reconcile propagates the refusal — the RPC layer maps it to 503.
    with pytest.raises(ChainDbMissingError):
        outbox_mod.reconcile_bridge_ledger()
    assert not (tmp_path / "data" / "ghost-4881" / "chain.db").exists()


def test_resolve_dead_letter_write_off(ledger_env, monkeypatch):
    """The deliberate write-off path: resolved rows stay for audit, stop
    counting as pending, refuse requeue, and refuse double-resolution."""
    engine, _db_path = ledger_env
    enqueue("register_transfer", "0xwo1", {"transfer_id": "0xwo1"}, error="down")
    with Session(engine) as session:
        session.execute(text("UPDATE bridge_ledger_outbox SET attempts=25 WHERE entity_id='0xwo1'"))
        session.commit()

    monkeypatch.setattr(bridge_ledger, "_request_status", _transient)
    assert retry_bridge_ledger_outbox() == 0
    dead_id = list_dead_letters()[0]["id"]
    assert list_dead_letters()[0]["resolved"] is False

    with pytest.raises(ValueError, match="confirm"):
        resolve_dead_letter(dead_id)
    with pytest.raises(ValueError, match="unknown resolution"):
        resolve_dead_letter(dead_id, resolution="bogus", confirm=True)
    with pytest.raises(KeyError):
        resolve_dead_letter(99999, confirm=True)

    result = resolve_dead_letter(dead_id, resolution="write_off", reason="monotonic-400: superseded", confirm=True)
    assert result["resolved"] is True
    assert result["resolution"] == "write_off"

    listed = list_dead_letters()[0]
    assert listed["resolved"] is True
    assert listed["resolution"] == "write_off"
    assert listed["resolution_reason"] == "monotonic-400: superseded"
    assert listed["payload"]["transfer_id"] == "0xwo1"  # audit payload survives

    # Resolution is terminal: no requeue, no double-resolve.
    with pytest.raises(ValueError, match="resolved"):
        requeue_dead_letter(dead_id, confirm=True)
    with pytest.raises(ValueError, match="already resolved"):
        resolve_dead_letter(dead_id, confirm=True)


def test_reconcile_bounded_by_limit(ledger_env, monkeypatch):
    """``limit`` is a hard cap: extra local rows are reported ``truncated``
    instead of pinning the worker for a full-table scan."""
    engine, _db_path = ledger_env
    with Session(engine) as session:
        for i in range(3):
            session.add(_transfer(f"0xbound{i}"))
        session.commit()

    monkeypatch.setattr(bridge_ledger, "_request_status", _ledger_get(transfer_row=None))
    report = reconcile_bridge_ledger(limit=2)
    assert report["checked_transfers"] == 2
    assert report["truncated"] is True
    assert report["limit"] == 2


def test_replay_honours_caller_deadline(ledger_env, monkeypatch):
    """Finalizer-deadline-aware replay: an already-past deadline delivers
    nothing and leaves every row parked for the next pass."""
    engine, _db_path = ledger_env
    enqueue("register_transfer", "0xdl1", {"transfer_id": "0xdl1"}, error="down")
    enqueue("register_transfer", "0xdl2", {"transfer_id": "0xdl2"}, error="down")

    calls: list[str] = []

    def _ok(method, path, **kwargs):
        calls.append(path)
        return _fake_response(), "ok", ""

    monkeypatch.setattr(bridge_ledger, "_request_status", _ok)
    assert retry_bridge_ledger_outbox(deadline=time.monotonic() - 1) == 0
    assert calls == []
    assert len(_outbox_rows(engine)) == 2

    assert retry_bridge_ledger_outbox(deadline=time.monotonic() + 60) == 2
    assert _outbox_rows(engine) == []


def test_status_rank_mirrors_router():
    """The outbox's monotonic-rank mirror must equal the ledger router's
    authority — drift between them would mis-classify ledger-ahead rows."""
    from aitbc_chain.cross_chain import bridge_ledger_outbox as outbox_mod
    from aitbc_chain.rpc.routers import bridge_ledger as router_mod

    assert outbox_mod._STATUS_RANK == router_mod._STATUS_RANK
