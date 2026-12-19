"""Tests for the rpc-hosted shared transfer ledger (issue #696).

Covers the ``/rpc/bridge/ledger/*`` route contract (register → pending →
status → read, monotonic writeback) and the intake/relayer wiring in
``bridge_transfer.py`` — write-through register when BRIDGE_LEDGER_URL is
set, service worklist for the relayer, and byte-for-byte local-scan
fallback when it is unset.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from aitbc_chain.base_models import CrossChainSwap, CrossChainTransfer
from aitbc_chain.config import settings
from aitbc_chain.cross_chain import bridge_ledger
from aitbc_chain.cross_chain.bridge import CrossChainBridge
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Account
from aitbc_chain.rpc.routers.bridge_ledger import (
    LedgerRegisterRequest,
    LedgerStatusRequest,
    LedgerSwapRegisterRequest,
    ledger_pending_route,
    ledger_read_route,
    ledger_register_route,
    ledger_status_route,
    ledger_swap_read_route,
    ledger_swap_register_route,
)


@pytest.fixture()
def engine():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def bridge(engine):
    return CrossChainBridge(lambda: Session(engine))


@pytest.fixture(name="ledger_db")
def ledger_db_fixture(session, monkeypatch):
    """Point the ledger route handlers' session_scope at the in-memory test session."""

    @contextmanager
    def _fake_scope(chain_id: str = "", **kwargs):
        yield session

    monkeypatch.setattr("aitbc_chain.database.session_scope", _fake_scope)
    return session


@pytest.fixture()
def development(monkeypatch):
    for var in ("ENVIRONMENT", "APP_ENV", "NODE_ENV"):
        monkeypatch.delenv(var, raising=False)
    return True


def _register_body(tid: str = "0xabc", target: str = "island-1") -> LedgerRegisterRequest:
    return LedgerRegisterRequest(
        transfer_id=tid,
        source_chain="bc-2",
        target_chain=target,
        sender="0xSENDER",
        recipient="0xRECIPIENT",
        amount=36_000_000,
        asset="native",
        status="pending",
        source_tx_hash=tid,
        lock_time=datetime(2026, 10, 1, tzinfo=UTC),
    )


def _seed_record(engine, tid: str, status: str = "pending", source: str = "chain-a", target: str = "bc-2.test"):
    with Session(engine) as session:
        record = CrossChainTransfer(
            transfer_id=tid,
            source_chain=source,
            target_chain=target,
            sender="0xSENDER",
            recipient="0xRECIPIENT",
            amount=1000,
            asset="native",
            status=status,
            source_tx_hash=tid,
            lock_time=datetime(2026, 10, 1, tzinfo=UTC),
        )
        session.add(record)
        session.commit()
        session.expunge(record)
        return record


class TestLedgerRouteContract:
    def test_register_pending_status_read_roundtrip(self, ledger_db):
        result = ledger_register_route(None, _register_body())
        assert result["created"] is True
        assert result["transfer"]["status"] == "pending"

        pending = ledger_pending_route(None, "island-1")
        assert pending["count"] == 1
        assert pending["transfers"][0]["transfer_id"] == "0xabc"

        # Other target chains see nothing.
        assert (ledger_pending_route(None, "other-chain"))["count"] == 0

        confirmed = ledger_status_route(None, "0xabc", LedgerStatusRequest(status="confirmed", target_tx_hash="0xrel"))
        assert confirmed["transfer"]["status"] == "confirmed"
        assert confirmed["transfer"]["target_tx_hash"] == "0xrel"

        row = ledger_read_route(None, "0xabc")
        assert row["transfer"]["status"] == "confirmed"
        assert row["transfer"]["target_tx_hash"] == "0xrel"

        completed = ledger_status_route(None, "0xabc", LedgerStatusRequest(status="completed"))
        assert completed["transfer"]["status"] == "completed"

    def test_register_is_idempotent_and_never_regresses(self, ledger_db):
        first = ledger_register_route(None, _register_body())
        assert first["created"] is True
        (ledger_status_route(None, "0xabc", LedgerStatusRequest(status="confirmed")))

        again = ledger_register_route(None, _register_body())
        assert again["created"] is False
        assert again["transfer"]["status"] == "confirmed"

    def test_monotonic_guard_rejects_out_of_order(self, ledger_db):
        (ledger_register_route(None, _register_body()))
        (ledger_status_route(None, "0xabc", LedgerStatusRequest(status="confirmed")))

        with pytest.raises(HTTPException) as exc:
            (ledger_status_route(None, "0xabc", LedgerStatusRequest(status="pending")))
        assert exc.value.status_code == 400

        (ledger_status_route(None, "0xabc", LedgerStatusRequest(status="completed")))
        with pytest.raises(HTTPException) as exc:
            (ledger_status_route(None, "0xabc", LedgerStatusRequest(status="confirmed")))
        assert exc.value.status_code == 400
        # A terminal row cannot move sideways into another terminal state.
        with pytest.raises(HTTPException) as exc:
            (ledger_status_route(None, "0xabc", LedgerStatusRequest(status="failed")))
        assert exc.value.status_code == 400

    def test_same_status_writeback_is_idempotent(self, ledger_db):
        (ledger_register_route(None, _register_body()))
        result = ledger_status_route(None, "0xabc", LedgerStatusRequest(status="pending"))
        assert result["transfer"]["status"] == "pending"

    def test_terminal_states_reachable(self, ledger_db):
        (ledger_register_route(None, _register_body()))
        result = ledger_status_route(None, "0xabc", LedgerStatusRequest(status="refunded"))
        assert result["transfer"]["status"] == "refunded"

    def test_status_unknown_transfer_404_and_bad_status_400(self, ledger_db):
        with pytest.raises(HTTPException) as exc:
            (ledger_status_route(None, "0xmissing", LedgerStatusRequest(status="confirmed")))
        assert exc.value.status_code == 404

        (ledger_register_route(None, _register_body()))
        with pytest.raises(HTTPException) as exc:
            (ledger_status_route(None, "0xabc", LedgerStatusRequest(status="bogus")))
        assert exc.value.status_code == 400

    def test_read_unknown_transfer_404(self, ledger_db):
        with pytest.raises(HTTPException) as exc:
            (ledger_read_route(None, "0xmissing"))
        assert exc.value.status_code == 404

    def test_pending_is_bounded_ordered_and_flags_truncation(self, ledger_db):
        """#1598: /pending serves at most `limit` rows, oldest first, and
        reports `truncated` when the backlog continues past the window."""
        base = datetime(2026, 10, 1, tzinfo=UTC)
        for i, tid in enumerate(("0xa", "0xb", "0xc")):
            ledger_db.add(
                CrossChainTransfer(
                    transfer_id=tid,
                    source_chain="chain-a",
                    target_chain="island-1",
                    sender="0xS",
                    recipient="0xR",
                    amount=1,
                    status="pending",
                    lock_time=base.replace(hour=i + 1),
                )
            )
        # A confirmed row and a different target must not appear.
        ledger_db.add(
            CrossChainTransfer(
                transfer_id="0xdone",
                source_chain="chain-a",
                target_chain="island-1",
                sender="0xS",
                recipient="0xR",
                amount=1,
                status="confirmed",
                lock_time=base,
            )
        )
        ledger_db.add(
            CrossChainTransfer(
                transfer_id="0xother",
                source_chain="chain-a",
                target_chain="island-9",
                sender="0xS",
                recipient="0xR",
                amount=1,
                status="pending",
                lock_time=base,
            )
        )
        ledger_db.commit()

        page = ledger_pending_route(None, "island-1", limit=2)
        assert page["count"] == 2
        assert page["limit"] == 2
        assert page["truncated"] is True
        # Oldest lock_time first — the backlog drains FIFO across polls.
        assert [t["transfer_id"] for t in page["transfers"]] == ["0xa", "0xb"]

        rest = ledger_pending_route(None, "island-1", limit=500)
        assert rest["count"] == 3
        assert rest["truncated"] is False
        assert [t["transfer_id"] for t in rest["transfers"]] == ["0xa", "0xb", "0xc"]

    def test_pending_limit_is_clamped(self, ledger_db):
        ledger_db.add(
            CrossChainTransfer(
                transfer_id="0xa",
                source_chain="chain-a",
                target_chain="island-1",
                sender="0xS",
                recipient="0xR",
                amount=1,
                status="pending",
            )
        )
        ledger_db.commit()
        assert ledger_pending_route(None, "island-1", limit=0)["limit"] == 1


class TestIntakeWriteThrough:
    def test_register_called_when_ledger_url_set(self, bridge, engine, development, monkeypatch):
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        calls = []

        def _fake_request_status(method, path, **kwargs):
            calls.append((method, path, kwargs))
            return object(), "ok", ""  # non-None response = success

        monkeypatch.setattr(bridge_ledger, "_request_status", _fake_request_status)
        with Session(engine) as session:
            session.add(Account(chain_id="chain-a", address="0xsender", balance=10_000, nonce=0))
            session.commit()

        transfer = bridge.initiate_transfer("chain-a", "bc-2.test", "0xsender", "0xrecipient", 1000)

        assert len(calls) == 1
        method, path, kwargs = calls[0]
        assert method == "POST"
        assert path == "/rpc/bridge/ledger/register"
        payload = kwargs["json"]
        assert payload["transfer_id"] == transfer.transfer_id
        assert payload["source_chain"] == "chain-a"
        assert payload["target_chain"] == "bc-2.test"
        assert payload["status"] == "pending"

    def test_no_register_when_ledger_url_unset(self, bridge, engine, development, monkeypatch):
        monkeypatch.setattr(settings, "bridge_ledger_url", "")
        calls = []
        monkeypatch.setattr(bridge_ledger, "_request_status", lambda *a, **k: calls.append((a, k)) or (object(), "ok", ""))
        with Session(engine) as session:
            session.add(Account(chain_id="chain-a", address="0xsender", balance=10_000, nonce=0))
            session.commit()

        bridge.initiate_transfer("chain-a", "bc-2.test", "0xsender", "0xrecipient", 1000)

        assert calls == []

    def test_register_failure_does_not_fail_the_lock(self, bridge, engine, development, monkeypatch):
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")

        def _boom(method, path, **kwargs):
            raise ConnectionError("ledger down")

        monkeypatch.setattr(bridge_ledger, "_request_status", _boom)
        with Session(engine) as session:
            session.add(Account(chain_id="chain-a", address="0xsender", balance=10_000, nonce=0))
            session.commit()

        transfer = bridge.initiate_transfer("chain-a", "bc-2.test", "0xsender", "0xrecipient", 1000)

        assert transfer.amount == 1000
        with Session(engine) as session:
            assert len(session.exec(select(CrossChainTransfer)).all()) == 1


class TestRelayerWorklist:
    """_pending_worklist: service-driven when armed, local scan otherwise."""

    def test_unset_url_uses_local_scan(self, bridge, engine, monkeypatch):
        monkeypatch.setattr(settings, "bridge_ledger_url", "")
        monkeypatch.setattr(
            bridge_ledger, "fetch_pending", lambda *a, **k: pytest.fail("fetch_pending called with ledger unset")
        )
        _seed_record(engine, "0xours", source="chain-a", target="bc-2.test")
        _seed_record(engine, "0xother_source", source="chain-b", target="bc-2.test")
        _seed_record(engine, "0xother_target", source="chain-a", target="island-9")

        worklist = bridge._pending_worklist("chain-a", "bc-2.test")

        assert [t.transfer_id for t in worklist] == ["0xours"]

    def test_service_worklist_materialises_local_row(self, bridge, engine, monkeypatch):
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        service_rows = [
            {
                "transfer_id": "0xremote",
                "source_chain": "chain-a",
                "target_chain": "bc-2.test",
                "sender": "0xS",
                "recipient": "0xR",
                "amount": 500,
                "asset": "native",
                "status": "pending",
                "source_tx_hash": "0xremote",
                "lock_time": "2026-10-01T00:00:00+00:00",
                "release_amount": None,
            },
            {
                "transfer_id": "0xother",
                "source_chain": "chain-b",
                "target_chain": "bc-2.test",
                "sender": "0xS",
                "recipient": "0xR",
                "amount": 1,
                "asset": "native",
            },
        ]
        monkeypatch.setattr(bridge_ledger, "fetch_pending", lambda target: service_rows)

        worklist = bridge._pending_worklist("chain-a", "bc-2.test")

        assert [t.transfer_id for t in worklist] == ["0xremote"]
        # The remote row was materialised locally so build_proof can read it.
        with Session(engine) as session:
            record = session.get(CrossChainTransfer, "0xremote")
            assert record is not None
            assert record.status == "pending"
            assert record.amount == 500
            # The chain-b row was filtered out and not materialised.
            assert session.get(CrossChainTransfer, "0xother") is None

    def test_service_outage_skips_the_pass(self, bridge, engine, monkeypatch):
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        monkeypatch.setattr(bridge_ledger, "fetch_pending", lambda target: None)
        _seed_record(engine, "0xlocal", source="chain-a", target="bc-2.test")

        assert bridge._pending_worklist("chain-a", "bc-2.test") == []

    def test_local_row_wins_over_service_copy(self, bridge, engine, monkeypatch):
        """An existing local record is never overwritten by the service row."""
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        _seed_record(engine, "0xdup", status="confirmed", source="chain-a", target="bc-2.test")
        monkeypatch.setattr(
            bridge_ledger,
            "fetch_pending",
            lambda target: [{"transfer_id": "0xdup", "source_chain": "chain-a", "target_chain": "bc-2.test", "amount": 999}],
        )

        worklist = bridge._pending_worklist("chain-a", "bc-2.test")

        with Session(engine) as session:
            assert session.get(CrossChainTransfer, "0xdup").status == "confirmed"
        assert worklist == []


class TestConfirmTimePropagation:
    """#2469: the ledger status route applies confirm_time even on
    same-status writebacks, and the finalizer's writeback forwards it —
    that is how a ledger host without the target store learns the release
    timestamp."""

    def test_same_status_writeback_applies_confirm_time(self, ledger_db):
        from datetime import datetime as _dt

        (ledger_register_route(None, _register_body()))
        stamp = _dt(2026, 11, 21, 22, 0, 0, tzinfo=UTC)
        (ledger_status_route(None, "0xabc", LedgerStatusRequest(status="confirmed", confirm_time=stamp)))
        row = ledger_read_route(None, "0xabc")
        assert row["transfer"]["confirm_time"] is not None
        # Same-status writeback stays idempotent for status but still
        # refreshes confirm_time — the propagation path for #2469.
        later = _dt(2026, 11, 21, 23, 0, 0, tzinfo=UTC)
        (ledger_status_route(None, "0xabc", LedgerStatusRequest(status="confirmed", confirm_time=later)))
        row = ledger_read_route(None, "0xabc")
        assert "23:00:00" in row["transfer"]["confirm_time"]

    def test_ledger_writeback_forwards_confirm_time(self, bridge, monkeypatch):
        calls = {}
        monkeypatch.setattr(bridge_ledger, "ledger_enabled", lambda: True)
        monkeypatch.setattr(
            bridge_ledger,
            "write_status",
            lambda *a, **k: calls.setdefault("kwargs", k) or True,
        )
        stamp = datetime(2026, 11, 21, 22, 0, 0, tzinfo=UTC)
        bridge._ledger_writeback("0xt1", "completed", target_tx_hash="0xrel", confirm_time=stamp)
        assert calls["kwargs"]["confirm_time"] == stamp


class TestFetchTransfer:
    """Client contract for the single-row ledger read (#4688)."""

    def test_fetch_transfer_returns_row_and_gets_path(self, monkeypatch):
        row = {"transfer_id": "0xt1", "status": "completed", "target_tx_hash": "0x" + "a" * 64}
        calls = []

        def _fake_request(method, path, **kwargs):
            calls.append((method, path))
            return httpx.Response(200, json={"transfer": row})

        monkeypatch.setattr(bridge_ledger, "_request", _fake_request)
        assert bridge_ledger.fetch_transfer("0xt1") == row
        assert calls == [("GET", "/rpc/bridge/ledger/0xt1")]

        # The id is path-quoted — a '/' can never escape into the route shape.
        calls.clear()
        bridge_ledger.fetch_transfer("a/b")
        assert calls == [("GET", "/rpc/bridge/ledger/a%2Fb")]

    @pytest.mark.parametrize(
        "response",
        [
            httpx.Response(200, json={"transfer": None}),
            httpx.Response(200, json={"transfer": "not-a-dict"}),
            httpx.Response(200, json={"other": 1}),
            httpx.Response(200, content=b"not-json"),
        ],
    )
    def test_fetch_transfer_bad_bodies_return_none(self, monkeypatch, response):
        calls = []

        def _fake_request(method, path, **kwargs):
            calls.append((method, path))
            return response

        monkeypatch.setattr(bridge_ledger, "_request", _fake_request)
        assert bridge_ledger.fetch_transfer("0xt1") is None
        assert calls == [("GET", "/rpc/bridge/ledger/0xt1")]

    def test_fetch_transfer_outage_returns_none(self, monkeypatch):
        calls = []

        def _fake_request(method, path, **kwargs):
            calls.append((method, path))
            return None

        monkeypatch.setattr(bridge_ledger, "_request", _fake_request)
        assert bridge_ledger.fetch_transfer("0xt1") is None
        assert calls == [("GET", "/rpc/bridge/ledger/0xt1")]


def _swap_body(sid: str = "swap_abc", tid: str = "0xabc") -> LedgerSwapRegisterRequest:
    return LedgerSwapRegisterRequest(
        swap_id=sid,
        transfer_id=tid,
        chain_id="bc-2",
        from_chain="bc-2",
        to_chain="island-1",
        from_token="AIT",
        to_token="AIT",
        amount="0.001",
        amount_units=36_000,
        expected_amount="0.001",
        min_amount="0",
        rate=1.0,
        total_fees="0.000001",
        slippage_tolerance=0.01,
        user_address="0xUSER",
        recipient="0xUSER",
        status="pending",
        created_at=datetime(2026, 12, 15, tzinfo=UTC),
    )


class TestLedgerSwapContract:
    """#4754: swap quote rows ride the shared ledger so swap ids resolve on
    store-less follower nodes — the local lookup's swap_id|transfer_id
    semantics are mirrored."""

    def test_swap_register_read_roundtrip(self, ledger_db):
        result = ledger_swap_register_route(None, _swap_body())
        assert result["created"] is True
        assert result["swap"]["swap_id"] == "swap_abc"
        assert result["swap"]["amount_units"] == 36_000

        row = ledger_swap_read_route(None, "swap_abc")
        assert row["swap"]["transfer_id"] == "0xabc"
        assert row["swap"]["to_chain"] == "island-1"

    def test_swap_register_is_idempotent(self, ledger_db):
        first = ledger_swap_register_route(None, _swap_body())
        assert first["created"] is True
        again = ledger_swap_register_route(None, _swap_body())
        assert again["created"] is False
        assert again["swap"]["swap_id"] == "swap_abc"

    def test_swap_read_matches_transfer_id(self, ledger_db):
        (ledger_swap_register_route(None, _swap_body()))
        row = ledger_swap_read_route(None, "0xabc")
        assert row["swap"]["swap_id"] == "swap_abc"

    def test_swap_read_unknown_404(self, ledger_db):
        with pytest.raises(HTTPException) as exc:
            ledger_swap_read_route(None, "swap_missing")
        assert exc.value.status_code == 404


class TestSwapLedgerClient:
    """Client contract for swap register/fetch (#4754)."""

    def _record(self) -> CrossChainSwap:
        return CrossChainSwap(
            swap_id="swap_abc",
            transfer_id="0xabc",
            chain_id="bc-2",
            from_chain="bc-2",
            to_chain="island-1",
            from_token="AIT",
            to_token="AIT",
            amount="0.001",
            amount_units=36_000,
            expected_amount="0.001",
            min_amount="0",
            rate=1.0,
            total_fees="0.000001",
            slippage_tolerance=0.01,
            user_address="0xUSER",
            recipient="0xUSER",
            status="pending",
            created_at=datetime(2026, 12, 15, tzinfo=UTC),
        )

    def test_register_swap_posts_payload(self, monkeypatch):
        calls = []

        def _fake_request_status(method, path, **kwargs):
            calls.append((method, path, kwargs))
            return object(), "ok", ""

        monkeypatch.setattr(bridge_ledger, "_request_status", _fake_request_status)
        assert bridge_ledger.register_swap(self._record()) is True
        assert len(calls) == 1
        method, path, kwargs = calls[0]
        assert method == "POST"
        assert path == "/rpc/bridge/ledger/swap/register"
        payload = kwargs["json"]
        assert payload["swap_id"] == "swap_abc"
        assert payload["transfer_id"] == "0xabc"
        assert payload["amount_units"] == 36_000
        assert payload["created_at"] == "2026-12-15T00:00:00+00:00"

    def test_register_swap_inert_when_unset(self, monkeypatch):
        # Real _request short-circuits on an empty ledger URL before any
        # HTTP client is built — the call returns False with no request.
        monkeypatch.setattr(settings, "bridge_ledger_url", "")
        assert bridge_ledger.register_swap(self._record()) is False

    def test_fetch_swap_returns_row(self, monkeypatch):
        row = {"swap_id": "swap_abc", "transfer_id": "0xabc", "status": "pending"}
        calls = []

        def _fake_request(method, path, **kwargs):
            calls.append((method, path))
            return httpx.Response(200, json={"swap": row})

        monkeypatch.setattr(bridge_ledger, "_request", _fake_request)
        assert bridge_ledger.fetch_swap("swap_abc") == row
        assert calls == [("GET", "/rpc/bridge/ledger/swap/swap_abc")]

        calls.clear()
        bridge_ledger.fetch_swap("a/b")
        assert calls == [("GET", "/rpc/bridge/ledger/swap/a%2Fb")]

    @pytest.mark.parametrize(
        "response",
        [
            httpx.Response(200, json={"swap": None}),
            httpx.Response(200, json={"swap": "not-a-dict"}),
            httpx.Response(200, json={"other": 1}),
            httpx.Response(200, content=b"not-json"),
        ],
    )
    def test_fetch_swap_bad_bodies_return_none(self, monkeypatch, response):
        def _fake_request(method, path, **kwargs):
            return response

        monkeypatch.setattr(bridge_ledger, "_request", _fake_request)
        assert bridge_ledger.fetch_swap("swap_abc") is None

    def test_fetch_swap_outage_returns_none(self, monkeypatch):
        monkeypatch.setattr(bridge_ledger, "_request", lambda *a, **k: None)
        assert bridge_ledger.fetch_swap("swap_abc") is None


class TestConcurrentRegisterUpsert:
    """#4882: concurrent duplicate registers ride the DB-level upsert — every
    caller gets a successful idempotent response and exactly one row lands,
    with no IntegrityError surfacing as a 503."""

    @staticmethod
    def _race_engine(tmp_path):
        # File-backed DB with real per-session connections: the race needs
        # distinct SQLite connections contending on the same rows, which the
        # shared-connection :memory: fixtures cannot express.
        engine = create_engine(
            f"sqlite:///{tmp_path / 'ledger_race.db'}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        chain_metadata.create_all(engine)
        return engine

    @staticmethod
    def _per_call_scope(engine):
        @contextmanager
        def _scope(chain_id: str = "", **kwargs):
            with Session(engine) as session:
                yield session

        return _scope

    @staticmethod
    def _hammer(route, body, n: int = 12):
        barrier = threading.Barrier(n)
        results: list[dict] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def one() -> None:
            barrier.wait()
            try:
                result = route(None, body)
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)
            else:
                with lock:
                    results.append(result)

        threads = [threading.Thread(target=one) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
        return results, errors

    def test_concurrent_transfer_register_one_row_all_success(self, tmp_path, monkeypatch):
        engine = self._race_engine(tmp_path)
        try:
            monkeypatch.setattr("aitbc_chain.database.session_scope", self._per_call_scope(engine))
            results, errors = self._hammer(ledger_register_route, _register_body("0xrace"))

            assert errors == []
            assert len(results) == 12
            assert sum(1 for r in results if r["created"]) == 1
            assert {r["transfer"]["transfer_id"] for r in results} == {"0xrace"}
            with Session(engine) as session:
                rows = session.exec(select(CrossChainTransfer).where(CrossChainTransfer.transfer_id == "0xrace")).all()
            assert len(rows) == 1
        finally:
            engine.dispose()

    def test_concurrent_swap_register_one_row_all_success(self, tmp_path, monkeypatch):
        engine = self._race_engine(tmp_path)
        try:
            monkeypatch.setattr("aitbc_chain.database.session_scope", self._per_call_scope(engine))
            results, errors = self._hammer(ledger_swap_register_route, _swap_body("swap_race"))

            assert errors == []
            assert len(results) == 12
            assert sum(1 for r in results if r["created"]) == 1
            assert {r["swap"]["swap_id"] for r in results} == {"swap_race"}
            with Session(engine) as session:
                rows = session.exec(select(CrossChainSwap).where(CrossChainSwap.swap_id == "swap_race")).all()
            assert len(rows) == 1
        finally:
            engine.dispose()

    def test_replay_returns_stored_row_for_changed_payload(self, ledger_db):
        """Intake fields are immutable on replay: a re-register carrying a
        different payload still returns the originally stored row."""
        first = ledger_register_route(None, _register_body())
        changed = _register_body()
        changed.amount = 999
        changed.recipient = "0xOTHER"
        again = ledger_register_route(None, changed)
        assert again["created"] is False
        assert again["transfer"]["amount"] == first["transfer"]["amount"]
        assert again["transfer"]["recipient"] == "0xRECIPIENT"

    def test_replay_never_overwrites_terminal_status(self, ledger_db):
        """A register replay after the relayer reached a terminal status must
        not regress it — status is owned by the monotonic /status writeback."""
        (ledger_register_route(None, _register_body()))
        (ledger_status_route(None, "0xabc", LedgerStatusRequest(status="completed")))
        again = ledger_register_route(None, _register_body())
        assert again["created"] is False
        assert again["transfer"]["status"] == "completed"
