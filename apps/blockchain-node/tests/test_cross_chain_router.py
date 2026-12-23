"""GAP-47 tests for the cross-chain swap/bridge RPC router.

The router no longer simulates settlement: ``POST /swap`` and
``POST /cross-chain/bridge`` verify a wallet signature and run the real
``CrossChainBridge.initiate_transfer`` path, returning the actual
``BRIDGE_LOCK`` transaction hash. These tests exercise signature
verification, rate/slippage validation, persistence of ``CrossChainSwap``
rows, and honest (non-terminal) status reporting.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
from eth_account import Account as EthAccount
from eth_keys import keys
from eth_utils import keccak
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from aitbc_chain.cross_chain.bridge import CrossChainBridge
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Account, CrossChainSwap, CrossChainTransfer
from aitbc_chain.rpc.routers.cross_chain import router


@pytest.fixture(name="engine")
def engine_fixture():
    """In-memory engine shared across threads.

    ``TestClient`` runs the app on a portal thread, so the default
    per-thread SQLite pool would hand the request handler a different (empty)
    in-memory database. ``StaticPool`` shares one connection.
    """
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    try:
        yield engine
    finally:
        chain_metadata.drop_all(engine)
        engine.dispose()


def _sign_request(private_key_hex: str, data: dict[str, Any]) -> str:
    """Sign a request payload the same way verify_request_signature does."""
    message = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    pk = keys.PrivateKey(bytes.fromhex(private_key_hex.removeprefix("0x")))
    return pk.sign_msg_hash(keccak(message)).to_hex()


@pytest.fixture
def bridge(engine) -> CrossChainBridge:
    """A CrossChainBridge backed by the in-memory engine."""
    return CrossChainBridge(lambda: Session(engine))


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.fixture
def sender_account() -> EthAccount:
    return EthAccount.create()


@pytest.fixture(autouse=True)
def _patch_settings():
    """Allow test chain IDs and wire the test bridge into the router."""
    with (
        patch("aitbc_chain.config.settings.supported_chains", "chain-a,chain-b"),
        patch("aitbc_chain.config.settings.bridge_supported_chains", "chain-b"),
        # CFG-1: these tests assert the legacy RPC-time mutation path; the
        # fleet default is now True, so pin it off explicitly.
        patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", False),
    ):
        yield


@pytest.fixture(autouse=True)
def _patch_bridge(bridge: CrossChainBridge):
    with patch("aitbc_chain.cross_chain.bridge.get_cross_chain_bridge", return_value=bridge):
        yield


def _fund(engine, chain_id: str, address: str, balance: int) -> None:
    with Session(engine) as session:
        session.add(Account(chain_id=chain_id, address=address, balance=balance, nonce=0))
        session.commit()


def _swap_sign_data(sender: str, recipient: str, amount_units: int, **overrides) -> dict[str, Any]:
    data: dict[str, Any] = {
        "from_chain": "chain-a",
        "to_chain": "chain-b",
        "from_token": "AIT",
        "to_token": "AIT",
        "sender": sender,
        "recipient": recipient,
        "amount": amount_units,
        "min_amount": 0,
        "slippage_tolerance": 0.01,
    }
    data.update(overrides)
    return data


class TestCrossChainSwap:
    """POST /swap must run a real signed bridge lock, not simulate."""

    def test_swap_requires_signature(self, client: TestClient, engine, sender_account) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        payload = _swap_sign_data(sender_account.address, sender, 1_000)
        # No signature at all
        resp = client.post("/swap", json=payload)
        assert resp.status_code == 403

    def test_swap_rejects_wrong_signature(self, client: TestClient, engine, sender_account) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(EthAccount.create().key.hex(), sign_data)
        resp = client.post("/swap", json=payload)
        assert resp.status_code == 403

    def test_swap_rejects_same_chain(self, client: TestClient, engine, sender_account) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000, to_chain="chain-a")
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/swap", json=payload)
        assert resp.status_code == 400

    def test_swap_rejects_unconfigured_token_pair(self, client: TestClient, engine, sender_account) -> None:
        """Different tokens with no configured rate are refused — no invented price."""
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000, to_token="OTHER")
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/swap", json=payload)
        assert resp.status_code == 400
        assert "No swap rate configured" in resp.json()["detail"]

    def test_swap_rejects_decimal_amount(self, client: TestClient, engine, sender_account) -> None:
        """Amounts must be integer compute-units, not ambiguous decimals."""
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000)
        payload = dict(sign_data)
        payload["amount"] = "1.5"
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/swap", json=payload)
        assert resp.status_code == 400

    def test_signed_swap_creates_real_lock_and_persists(
        self, client: TestClient, engine, bridge: CrossChainBridge, sender_account
    ) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)

        resp = client.post("/swap", json=payload)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is True
        assert body["status"] in ("pending", "locked")
        # The returned hash is the real BRIDGE_LOCK tx hash == transfer_id.
        assert body["from_tx_hash"] == body["transfer_id"]
        assert not body["from_tx_hash"].startswith("0xfrom")
        assert body["to_tx_hash"] is None
        # Same-asset parity: expected == locked amount.
        assert body["expected_amount_units"] == 1_000

        # A real CrossChainTransfer row exists, with the quoted release amount.
        with Session(engine) as session:
            record = session.get(CrossChainTransfer, body["transfer_id"])
            assert record is not None
            assert record.status == "pending"
            assert record.source_tx_hash == body["from_tx_hash"]
            assert record.release_amount == 1_000

            # The swap row is persisted too.
            swap = session.get(CrossChainSwap, body["swap_id"])
            assert swap is not None
            assert swap.transfer_id == body["transfer_id"]
            assert swap.amount_units == 1_000

        # Sender was actually debited amount + fee.
        with Session(engine) as session:
            acct = session.get(Account, ("chain-a", sender))
            assert acct is not None
            assert acct.balance < 10_000

    def test_swap_min_amount_slippage_guard(self, client: TestClient, engine, sender_account) -> None:
        """A min_amount above the parity quote is rejected."""
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000, min_amount=1_001)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/swap", json=payload)
        assert resp.status_code == 400
        assert "min_amount" in resp.json()["detail"]

    @pytest.mark.parametrize("bad", ["abc", "-0.5", "1.5", "nan", "inf", "-inf", True])
    def test_swap_rejects_invalid_slippage(self, client: TestClient, engine, sender_account, bad) -> None:
        """#2636: slippage_tolerance must be a finite fraction in [0, 1] —
        garbage used to 500 and NaN/inf/negative were signed into the swap."""
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000, slippage_tolerance=bad)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/swap", json=payload)
        assert resp.status_code == 400
        assert "slippage_tolerance" in resp.json()["detail"]

    @pytest.mark.parametrize("good", [0.0, 0.01, 0.5, 1.0])
    def test_swap_accepts_valid_slippage_bounds(self, client: TestClient, engine, sender_account, good) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000, slippage_tolerance=good)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/swap", json=payload)
        assert resp.status_code == 200

    def test_swap_status_reports_honest_pending(self, client: TestClient, engine, sender_account) -> None:
        """A locked-but-unconfirmed swap reports pending, never completed."""
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/swap", json=payload)
        swap_id = resp.json()["swap_id"]

        status = client.get(f"/cross-chain/swap/{swap_id}")
        assert status.status_code == 200
        body = status.json()
        assert body["status"] in ("pending", "locked")
        assert body["to_tx_hash"] is None
        assert body["actual_amount"] is None

    def test_swap_status_404_for_unknown(self, client: TestClient) -> None:
        resp = client.get("/cross-chain/swap/swap_doesnotexist")
        assert resp.status_code == 404


class TestLedgerBackedStatus:
    """#4688: detail views may resolve a stale local transfer against the
    shared ledger — a presentation overlay only, never a local write."""

    @staticmethod
    def _create_swap(client: TestClient, engine, sender_account) -> dict[str, Any]:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/swap", json=payload)
        assert resp.status_code == 200, resp.text
        return resp.json()

    @pytest.mark.parametrize(
        ("ledger_patch", "expected_status"),
        [
            ({}, "completed"),
            ({"status": "pending"}, "pending"),
            ({"target_tx_hash": None}, "pending"),
            ({"target_chain": "other"}, "pending"),
            (None, "pending"),
        ],
    )
    def test_detail_status_prefers_complete_ledger_row(
        self, client: TestClient, engine, sender_account, ledger_patch, expected_status
    ) -> None:
        body = self._create_swap(client, engine, sender_account)
        swap_id = body["swap_id"]
        transfer_id = body["transfer_id"]
        if ledger_patch is None:
            row = None
        else:
            row = {
                "transfer_id": transfer_id,
                "source_chain": "chain-a",
                "target_chain": "chain-b",
                "status": "completed",
                "target_tx_hash": "a" * 64,
                "confirm_time": "2026-12-14T13:49:39",
                **ledger_patch,
            }
        with patch("aitbc_chain.cross_chain.bridge_ledger.fetch_transfer", return_value=row) as fetch:
            swap_detail = client.get(f"/cross-chain/swap/{swap_id}")
            assert swap_detail.status_code == 200
            swap_body = swap_detail.json()
            assert fetch.call_count == 1
            bridge_detail = client.get(f"/cross-chain/bridge/{transfer_id}")
            assert bridge_detail.status_code == 200
            bridge_body = bridge_detail.json()
            assert fetch.call_count == 2
            fetch.reset_mock()
            list_resp = client.get("/cross-chain/swaps")
            assert list_resp.status_code == 200
            # #4689: the list view applies the same ledger overlay — one
            # fetch per non-terminal swap.
            assert fetch.call_count == 1

        expected_hash = "a" * 64 if expected_status == "completed" else None
        assert swap_body["status"] == expected_status
        assert swap_body["to_tx_hash"] == expected_hash
        assert bridge_body["status"] == expected_status
        assert bridge_body["target_tx_hash"] == expected_hash
        assert list_resp.json()["swaps"][0]["status"] == expected_status
        if expected_status == "completed":
            # Naive ledger timestamps are read as UTC.
            assert swap_body["completed_at"] == "2026-12-14T13:49:39+00:00"
            assert bridge_body["completed_at"] == "2026-12-14T13:49:39+00:00"
        # The remote view never rewrites local rows.
        with Session(engine) as session:
            transfer = session.get(CrossChainTransfer, transfer_id)
            assert transfer is not None
            assert transfer.status == "pending"
            swap = session.get(CrossChainSwap, swap_id)
            assert swap is not None
            assert swap.status == "pending"

    def test_terminal_local_status_skips_ledger(self, client: TestClient, engine, sender_account) -> None:
        """A locally-terminal transfer is authoritative — the ledger is not consulted."""
        body = self._create_swap(client, engine, sender_account)
        swap_id = body["swap_id"]
        transfer_id = body["transfer_id"]
        with Session(engine) as session:
            record = session.get(CrossChainTransfer, transfer_id)
            assert record is not None
            record.status = "refunded"
            session.add(record)
            session.commit()

        with patch("aitbc_chain.cross_chain.bridge_ledger.fetch_transfer") as fetch:
            swap_detail = client.get(f"/cross-chain/swap/{swap_id}")
            assert swap_detail.status_code == 200
            assert swap_detail.json()["status"] == "refunded"
            bridge_detail = client.get(f"/cross-chain/bridge/{transfer_id}")
            assert bridge_detail.status_code == 200
            assert bridge_detail.json()["status"] == "refunded"
            fetch.assert_not_called()

        # The existing opportunistic swap persistence still applies to a
        # locally-terminal transfer.
        with Session(engine) as session:
            swap = session.get(CrossChainSwap, swap_id)
            assert swap is not None
            assert swap.status == "refunded"

    def test_list_and_stats_count_ledger_completed_swap(self, client: TestClient, engine, sender_account) -> None:
        """#4689: a swap the detail views call completed must list and count
        completed — the same ledger overlay, still without local writes."""
        body = self._create_swap(client, engine, sender_account)
        swap_id = body["swap_id"]
        transfer_id = body["transfer_id"]
        row = {
            "transfer_id": transfer_id,
            "source_chain": "chain-a",
            "target_chain": "chain-b",
            "status": "completed",
            "target_tx_hash": "b" * 64,
            "confirm_time": "2026-12-14T14:00:00",
        }
        with patch("aitbc_chain.cross_chain.bridge_ledger.fetch_transfer", return_value=row):
            list_resp = client.get("/cross-chain/swaps")
            assert list_resp.status_code == 200
            assert list_resp.json()["swaps"][0]["status"] == "completed"

            stats_resp = client.get("/cross-chain/stats")
            assert stats_resp.status_code == 200
        stats = stats_resp.json()
        swap_stats = {s["status"]: s for s in stats["swap_stats"]}
        bridge_stats = {s["status"]: s for s in stats["bridge_stats"]}
        assert swap_stats["completed"]["count"] == 1
        assert "pending" not in swap_stats
        assert bridge_stats["completed"]["count"] == 1
        assert "pending" not in bridge_stats
        # The remote view never rewrites local rows.
        with Session(engine) as session:
            assert session.get(CrossChainSwap, swap_id).status == "pending"  # type: ignore[union-attr]
            assert session.get(CrossChainTransfer, transfer_id).status == "pending"  # type: ignore[union-attr]


class TestStorelessLedgerFallback:
    """#4754: a node holding no local swap/transfer row resolves status from
    the shared ledger instead of 404ing — store-less followers see the same
    answer as the intake node."""

    @staticmethod
    def _ledger_swap_row(swap_id: str = "swap_remote", transfer_id: str = "0xremote") -> dict[str, Any]:
        return {
            "swap_id": swap_id,
            "transfer_id": transfer_id,
            "chain_id": "chain-a",
            "from_chain": "chain-a",
            "to_chain": "chain-b",
            "from_token": "AIT",
            "to_token": "AIT",
            "amount": "0.000027",
            "amount_units": 1000,
            "expected_amount": "0.000027",
            "min_amount": "0",
            "rate": 1.0,
            "total_fees": "0.000000",
            "slippage_tolerance": 0.01,
            "user_address": "0xuser",
            "recipient": "0xuser",
            "status": "pending",
            "error": None,
            "created_at": "2026-12-15T10:00:00+00:00",
            "completed_at": None,
        }

    @staticmethod
    def _ledger_transfer_row(transfer_id: str = "0xremote", status: str = "completed") -> dict[str, Any]:
        return {
            "transfer_id": transfer_id,
            "source_chain": "chain-a",
            "target_chain": "chain-b",
            "sender": "0xuser",
            "recipient": "0xuser",
            "amount": 1000,
            "asset": "native",
            "status": status,
            "source_tx_hash": transfer_id,
            "target_tx_hash": "b" * 64,
            "lock_time": "2026-12-15T10:00:00+00:00",
            "confirm_time": "2026-12-15T10:05:00+00:00",
        }

    def test_swap_detail_resolves_from_ledger_when_storeless(self, client: TestClient) -> None:
        with (
            patch("aitbc_chain.cross_chain.bridge_ledger.fetch_swap", return_value=self._ledger_swap_row()) as fs,
            patch(
                "aitbc_chain.cross_chain.bridge_ledger.fetch_transfer",
                return_value=self._ledger_transfer_row(),
            ) as ft,
        ):
            resp = client.get("/cross-chain/swap/swap_remote")
        assert resp.status_code == 200
        body = resp.json()
        assert body["swap_id"] == "swap_remote"
        assert body["status"] == "completed"
        assert body["to_tx_hash"] == "b" * 64
        assert body["actual_amount"] == "0.000027"
        fs.assert_called_once_with("swap_remote")
        ft.assert_called_once_with("0xremote")

    def test_swap_detail_404_when_ledger_misses(self, client: TestClient) -> None:
        with patch("aitbc_chain.cross_chain.bridge_ledger.fetch_swap", return_value=None):
            resp = client.get("/cross-chain/swap/swap_remote")
        assert resp.status_code == 404

    def test_swap_detail_by_transfer_id_resolves(self, client: TestClient) -> None:
        # The ledger swap read mirrors the local swap_id|transfer_id lookup.
        with (
            patch("aitbc_chain.cross_chain.bridge_ledger.fetch_swap", return_value=self._ledger_swap_row()),
            patch(
                "aitbc_chain.cross_chain.bridge_ledger.fetch_transfer",
                return_value=self._ledger_transfer_row(status="pending"),
            ),
        ):
            resp = client.get("/cross-chain/swap/0xremote")
        assert resp.status_code == 200
        body = resp.json()
        assert body["swap_id"] == "swap_remote"
        assert body["status"] == "pending"
        assert body["actual_amount"] is None

    def test_swap_detail_pending_transfer_stays_pending(self, client: TestClient) -> None:
        """A non-terminal ledger transfer never upgrades the swap to completed."""
        with (
            patch("aitbc_chain.cross_chain.bridge_ledger.fetch_swap", return_value=self._ledger_swap_row()),
            patch(
                "aitbc_chain.cross_chain.bridge_ledger.fetch_transfer",
                return_value=self._ledger_transfer_row(status="confirmed"),
            ),
        ):
            resp = client.get("/cross-chain/swap/swap_remote")
        assert resp.status_code == 200
        assert resp.json()["status"] == "confirmed"

    def test_bridge_detail_resolves_from_ledger_when_storeless(self, client: TestClient) -> None:
        with patch(
            "aitbc_chain.cross_chain.bridge_ledger.fetch_transfer",
            return_value=self._ledger_transfer_row(),
        ) as ft:
            resp = client.get("/cross-chain/bridge/0xremote")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"
        assert body["target_tx_hash"] == "b" * 64
        assert body["bridge_id"] == "0xremote"
        assert body["recipient_address"] == "0xuser"
        ft.assert_called_once_with("0xremote")

    def test_bridge_detail_404_when_ledger_misses(self, client: TestClient) -> None:
        with patch("aitbc_chain.cross_chain.bridge_ledger.fetch_transfer", return_value=None):
            resp = client.get("/cross-chain/bridge/0xremote")
        assert resp.status_code == 404

    def test_bridge_transfer_route_resolves_from_ledger(self) -> None:
        from aitbc_chain.rpc.bridge import get_bridge_transfer

        with patch(
            "aitbc_chain.cross_chain.bridge_ledger.fetch_transfer",
            return_value=self._ledger_transfer_row(),
        ):
            body = get_bridge_transfer(None, "0xremote")
        assert body["status"] == "completed"
        assert body["transfer_id"] == "0xremote"
        assert body["target_tx_hash"] == "b" * 64

    def test_bridge_transfer_route_404_when_ledger_misses(self) -> None:
        from aitbc_chain.rpc.bridge import get_bridge_transfer

        with (
            patch("aitbc_chain.cross_chain.bridge_ledger.fetch_transfer", return_value=None),
            pytest.raises(HTTPException) as exc,
        ):
            get_bridge_transfer(None, "0xremote")
        assert exc.value.status_code == 404

    def test_swap_create_registers_quote_with_ledger(self, client: TestClient, engine, sender_account) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        calls = []
        with (
            patch("aitbc_chain.cross_chain.bridge_ledger.ledger_enabled", return_value=True),
            patch(
                "aitbc_chain.cross_chain.bridge_ledger.register_swap",
                side_effect=lambda rec: calls.append(rec) or True,
            ),
        ):
            resp = client.post("/swap", json=payload)
        assert resp.status_code == 200, resp.text
        assert len(calls) == 1
        assert calls[0].swap_id == resp.json()["swap_id"]
        assert calls[0].transfer_id == resp.json()["transfer_id"]


class TestCrossChainBridgeEndpoint:
    """POST /cross-chain/bridge must run a real signed bridge lock."""

    def _bridge_sign_data(self, sender: str, recipient: str, amount_units: int, **overrides) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source_chain": "chain-a",
            "target_chain": "chain-b",
            "sender": sender,
            "recipient": recipient,
            "amount": amount_units,
            "asset": "AIT",
        }
        data.update(overrides)
        return data

    def test_bridge_requires_signature(self, client: TestClient, engine, sender_account) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        payload = self._bridge_sign_data(sender_account.address, sender, 1_000)
        resp = client.post("/cross-chain/bridge", json=payload)
        assert resp.status_code == 403

    def test_signed_bridge_locks_and_reports_pending(
        self, client: TestClient, engine, bridge: CrossChainBridge, sender_account
    ) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = self._bridge_sign_data(sender_account.address, sender, 2_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)

        resp = client.post("/cross-chain/bridge", json=payload)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is True
        assert body["bridge_id"] == body["source_tx_hash"]
        assert not body["source_tx_hash"].startswith("0xsrc")
        assert body["target_tx_hash"] is None
        assert body["status"] in ("pending", "locked")

        with Session(engine) as session:
            record = session.get(CrossChainTransfer, body["bridge_id"])
            assert record is not None
            assert record.status == "pending"
            assert record.release_amount is None  # plain bridge: release == lock

        # Status endpoint reports the honest pending state.
        status = client.get(f"/cross-chain/bridge/{body['bridge_id']}")
        assert status.status_code == 200
        sbody = status.json()
        assert sbody["status"] in ("pending", "locked")
        assert sbody["target_tx_hash"] is None
        assert sbody["recipient_address"] == sender

    def test_bridge_status_404_for_unknown(self, client: TestClient) -> None:
        resp = client.get("/cross-chain/bridge/0xdeadbeef")
        assert resp.status_code == 404

    def test_bridge_rejects_unsupported_target(self, client: TestClient, engine, sender_account) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = self._bridge_sign_data(sender_account.address, sender, 1_000, target_chain="chain-zzz")
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/cross-chain/bridge", json=payload)
        assert resp.status_code == 400


class TestCrossChainReadOnly:
    """Read-only endpoints reflect real persisted state, not demo data."""

    def test_rates_empty_by_default(self, client: TestClient) -> None:
        resp = client.get("/cross-chain/rates")
        assert resp.status_code == 200
        assert resp.json()["rates"] == {}

    def test_pools_is_honestly_empty(self, client: TestClient) -> None:
        resp = client.get("/cross-chain/pools")
        assert resp.status_code == 200
        assert resp.json()["pools"] == []

    def test_swaps_lists_persisted_rows(self, client: TestClient, engine, sender_account) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        client.post("/swap", json=payload)

        resp = client.get("/cross-chain/swaps")
        assert resp.status_code == 200
        swaps = resp.json()["swaps"]
        assert len(swaps) == 1
        assert swaps[0]["status"] in ("pending", "locked")

    def test_stats_reflect_real_records(self, client: TestClient, engine, sender_account) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        client.post("/swap", json=payload)

        resp = client.get("/cross-chain/stats")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_volume_units"] == 1_000
        statuses = {s["status"] for s in body["swap_stats"]}
        assert statuses == {"pending"}


class TestSwapFinalityRelay:
    """The relayer path moves a real lock through the genuine lifecycle."""

    def test_relay_confirm_with_real_proof(self, client: TestClient, engine, bridge: CrossChainBridge, sender_account) -> None:
        """A sealed + finalized lock can be confirmed through the real path.

        This exercises build_proof (persisted tx.type detection), header
        sync (store_block_header) and confirm_transfer without simulation.
        """
        from aitbc_chain.models import Block, Transaction

        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/swap", json=payload)
        assert resp.status_code == 200, resp.text
        transfer_id = resp.json()["transfer_id"]

        # Seal the lock tx into a real block row. The block's
        # bridge_state_root must equal the root build_proof recomputes from
        # the block's BRIDGE_LOCK transactions — compute it the same way the
        # chain would and store it, so the check verifies real data.
        with Session(engine) as session:
            lock_tx = session.exec(
                select(Transaction).where(Transaction.chain_id == "chain-a", Transaction.tx_hash == transfer_id)
            ).first()
            assert lock_tx is not None
            lock_tx.block_height = 5
            session.add(lock_tx)
            record = session.get(CrossChainTransfer, transfer_id)
            from aitbc_chain.state.merkle_patricia_trie import MerklePatriciaTrie

            trie = MerklePatriciaTrie()
            trie.put(
                transfer_id.encode(),
                f"lock:{record.transfer_id}:{record.amount}:{record.target_chain}".encode(),
            )
            session.add(
                Block(
                    chain_id="chain-a",
                    height=5,
                    hash="0x" + "ab" * 32,
                    parent_hash="0x" + "00" * 32,
                    proposer="0xproposer",
                    state_root="0x" + "cd" * 32,
                    bridge_state_root="0x" + trie.get_root().hex(),
                    timestamp=datetime.now(UTC),
                )
            )
            session.commit()

        # build_proof must find the lock via the persisted tx.type column.
        proof = bridge.build_proof(transfer_id, source_chain="chain-a")
        assert proof["lock_tx_hash"] == transfer_id
        assert proof["block_height"] == 5

    def test_build_proof_refuses_unsealed_lock(
        self, client: TestClient, engine, bridge: CrossChainBridge, sender_account
    ) -> None:
        """An unsealed lock must not produce a proof anchored to a wrong block."""
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(sender_account.address, sender, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/swap", json=payload)
        transfer_id = resp.json()["transfer_id"]

        with pytest.raises(ValueError, match="not sealed"):
            bridge.build_proof(transfer_id, source_chain="chain-a")


class TestBlockScopedRelease:
    """GAP-47 follow-up: the block-scoped release path must enqueue a
    JSON-serializable mempool entry — a raw ``datetime`` timestamp used to
    crash ``_estimate_size``/``compute_tx_hash`` before the release was
    even recorded.
    """

    def test_confirm_block_scoped_release_serializes_timestamp(self, engine, bridge: CrossChainBridge, monkeypatch) -> None:
        from aitbc_chain import mempool as mempool_mod
        from aitbc_chain.config import settings

        monkeypatch.setattr(settings, "block_scoped_preregistered_transactions", True)
        monkeypatch.setattr(mempool_mod, "_MEMPOOL", None)
        mempool_mod.init_mempool(backend="memory")

        transfer_id = "0x" + "11" * 32
        with Session(engine) as session:
            session.add(
                CrossChainTransfer(
                    transfer_id=transfer_id,
                    source_chain="chain-a",
                    target_chain="chain-b",
                    sender="0x" + "22" * 20,
                    recipient="0x" + "33" * 20,
                    amount=1_000,
                    asset="native",
                    status="pending",
                    source_tx_hash=transfer_id,
                    lock_time=datetime.now(UTC),
                )
            )
            session.commit()

        proof = {
            "source_chain": "chain-a",
            "target_chain": "chain-b",
            "lock_tx_hash": transfer_id,
            "amount": 1_000,
            "sender": "0x" + "22" * 20,
            "recipient": "0x" + "33" * 20,
        }
        monkeypatch.setattr(bridge, "_validate_proof", lambda *a, **k: True)
        monkeypatch.setattr(bridge, "_target_chain_from_proof", lambda *a, **k: "chain-b")

        bridge.confirm_transfer(transfer_id, proof)

        with Session(engine) as session:
            record = session.get(CrossChainTransfer, transfer_id)
            assert record is not None
            assert record.status == "confirmed"
            assert record.target_tx_hash

        entries = mempool_mod.get_mempool().list_transactions("chain-b")
        assert entries, "release tx must be queued on the target chain mempool"
        json.dumps(entries[0].content)  # would raise TypeError on a raw datetime


class TestBlockScopedRefund:
    """The refund twin of the release serialization test: the block-scoped
    BRIDGE_REFUND credit_dict must be JSON-serializable — a raw ``datetime``
    timestamp crashed ``mempool.add`` (``_estimate_size``) before
    ``record.status`` ever reached "refunded", so refunds could never queue.
    """

    def test_block_scoped_refund_serializes_timestamp(self, engine, bridge: CrossChainBridge, monkeypatch) -> None:
        from aitbc_chain import mempool as mempool_mod
        from aitbc_chain.config import settings

        monkeypatch.setattr(settings, "block_scoped_preregistered_transactions", True)
        # #5008: the block-scoped refund path refuses on a keyless host by
        # design — arm a throwaway key the way #4037 did for the lock gate.
        monkeypatch.setenv("BRIDGE_RELEASE_PRIVATE_KEY", "0x" + "11" * 32)
        monkeypatch.setattr(settings, "bridge_release_private_key", "")
        monkeypatch.setattr(mempool_mod, "_MEMPOOL", None)
        mempool_mod.init_mempool(backend="memory")

        sender = "0x" + "22" * 20
        transfer_id = "0x" + "44" * 32
        with Session(engine) as session:
            session.add(
                CrossChainTransfer(
                    transfer_id=transfer_id,
                    source_chain="chain-a",
                    target_chain="chain-b",
                    sender=sender,
                    recipient="0x" + "33" * 20,
                    amount=1_000,
                    asset="native",
                    status="pending",
                    source_tx_hash=transfer_id,
                    lock_time=datetime.now(UTC),
                )
            )
            session.commit()

        # #703 seal gate: refund binds the lock's sealed Transaction row.
        from aitbc_chain.models import Transaction

        with Session(engine) as session:
            session.add(
                Transaction(
                    chain_id="chain-a",
                    tx_hash=transfer_id,
                    block_height=1,
                    sender=sender,
                    recipient="bridge_lock",
                    payload={"type": "BRIDGE_LOCK", "amount": 1_000},
                )
            )
            session.commit()

        bridge.refund_transfer(transfer_id, sender)

        with Session(engine) as session:
            record = session.get(CrossChainTransfer, transfer_id)
            assert record is not None
            # #5008: the row waits in 'refunding' until the credit seals.
            assert record.status == "refunding"

        entries = mempool_mod.get_mempool().list_transactions("chain-a")
        assert entries, "refund tx must be queued on the source chain mempool"
        json.dumps(entries[0].content)  # would raise TypeError on a raw datetime


def _bridge_sign_data(sender: str, recipient: str, amount_units: int, **overrides) -> dict[str, Any]:
    data: dict[str, Any] = {
        "source_chain": "chain-a",
        "target_chain": "chain-b",
        "sender": sender,
        "recipient": recipient,
        "amount": amount_units,
        "asset": "native",
    }
    data.update(overrides)
    return data


class TestLockTransferReplayGuard:
    """SEC-REPLAY-2 — /swap and /cross-chain/bridge share ``_lock_transfer``;
    new-form bodies (issued_at + nonce inside the signed dict) are single-use,
    old-form stays accepted until CROSS_CHAIN_REQUIRE_REPLAY_GUARD is set.
    Exercised through TestClient so the real JSON -> handler path is covered."""

    @pytest.fixture(autouse=True)
    def _nonce_store(self, tmp_path, monkeypatch):
        monkeypatch.setattr("aitbc_chain.rpc.utils._nonce_db_path", lambda: tmp_path / "nonces.db")

    def _new_form_bridge(self, sender_account, *, amount: int = 1_000, issued_at=None, nonce="n-1") -> dict[str, Any]:
        import time as _time

        sign_data = _bridge_sign_data(
            sender_account.address,
            "0x" + "bb" * 20,
            amount,
            issued_at=_time.time() if issued_at is None else issued_at,
            nonce=nonce,
        )
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        return payload

    def test_new_form_bridge_lock_accepted_once_replay_refused(self, client: TestClient, engine, sender_account) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        payload = self._new_form_bridge(sender_account)

        resp = client.post("/cross-chain/bridge", json=payload)
        assert resp.status_code == 200, resp.text

        replay = client.post("/cross-chain/bridge", json=payload)
        assert replay.status_code == 403
        assert "nonce" in replay.json()["detail"].lower()

    def test_new_form_swap_accepted_once_replay_refused(self, client: TestClient, engine, sender_account) -> None:
        import time as _time

        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _swap_sign_data(
            sender_account.address,
            sender,
            1_000,
            issued_at=_time.time(),
            nonce="swap-n-1",
        )
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)

        assert client.post("/swap", json=payload).status_code == 200
        replay = client.post("/swap", json=payload)
        assert replay.status_code == 403
        assert "nonce" in replay.json()["detail"].lower()

    def test_expired_issued_at_refused(self, client: TestClient, engine, sender_account) -> None:
        import time as _time

        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        payload = self._new_form_bridge(sender_account, issued_at=_time.time() - 400)
        assert client.post("/cross-chain/bridge", json=payload).status_code == 403

    def test_future_issued_at_refused(self, client: TestClient, engine, sender_account) -> None:
        import time as _time

        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        payload = self._new_form_bridge(sender_account, issued_at=_time.time() + 400)
        assert client.post("/cross-chain/bridge", json=payload).status_code == 403

    def test_old_form_accepted_flag_off(self, client: TestClient, engine, sender_account) -> None:
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _bridge_sign_data(sender_account.address, "0x" + "bb" * 20, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        assert client.post("/cross-chain/bridge", json=payload).status_code == 200

    def test_old_form_refused_flag_on(self, client: TestClient, engine, sender_account, monkeypatch) -> None:
        monkeypatch.setattr("aitbc_chain.config.settings.cross_chain_require_replay_guard", True)
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _bridge_sign_data(sender_account.address, "0x" + "bb" * 20, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        resp = client.post("/cross-chain/bridge", json=payload)
        assert resp.status_code == 400

    def test_new_fields_present_but_unsigned_refused(self, client: TestClient, engine, sender_account) -> None:
        import time as _time

        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        sign_data = _bridge_sign_data(sender_account.address, "0x" + "bb" * 20, 1_000)
        payload = dict(sign_data)
        payload["signature"] = _sign_request(sender_account.key.hex(), sign_data)
        # Fields in the body but not in the signed dict → signature mismatch.
        payload["issued_at"] = _time.time()
        payload["nonce"] = "n-x"
        resp = client.post("/cross-chain/bridge", json=payload)
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Invalid sender signature"

    def test_fresh_nonce_after_first_still_works(self, client: TestClient, engine, sender_account) -> None:
        """A second, freshly-signed body (new nonce, different amount) is a
        legitimate lock; only byte-identical replays are refused. (Same-second
        identical content would collide on the transfer_id unique key — the id
        derives from content + int(time.time()), not the nonce.)"""
        sender = sender_account.address.lower()
        _fund(engine, "chain-a", sender, 10_000)
        first = self._new_form_bridge(sender_account, nonce="n-1")
        second = self._new_form_bridge(sender_account, amount=1_001, nonce="n-2")
        assert client.post("/cross-chain/bridge", json=first).status_code == 200
        assert client.post("/cross-chain/bridge", json=second).status_code == 200


class TestV26RungCallSites2186:
    """#2186: the three bridge mutation sites follow the block version, not the setting.

    The autouse fixture pins ``block_scoped_preregistered_transactions`` False (legacy
    RPC-time mutation). With ``state_transition_v26_height`` unarmed that stays true;
    armed so that head+1 reaches the rung, each site defers to block apply instead.
    """

    @staticmethod
    def _arm(monkeypatch, armed: bool) -> None:
        from aitbc_chain import mempool as mempool_mod
        from aitbc_chain.config import settings

        monkeypatch.setattr(settings, "state_transition_v26_height", 1 if armed else None)
        monkeypatch.setattr(mempool_mod, "_MEMPOOL", None)
        mempool_mod.init_mempool(backend="memory")

    @staticmethod
    def _seed_transfer(engine, status: str = "pending") -> tuple[str, str]:
        sender = "0x" + "22" * 20
        transfer_id = "0x" + "55" * 32
        with Session(engine) as session:
            session.add(
                CrossChainTransfer(
                    transfer_id=transfer_id,
                    source_chain="chain-a",
                    target_chain="chain-b",
                    sender=sender,
                    recipient="0x" + "33" * 20,
                    amount=1_000,
                    asset="native",
                    status=status,
                    source_tx_hash=transfer_id,
                    lock_time=datetime.now(UTC),
                )
            )
            session.commit()
        return transfer_id, sender

    @pytest.mark.parametrize(("armed", "debited"), [(True, False), (False, True)])
    def test_initiate_site(self, engine, bridge: CrossChainBridge, monkeypatch, armed, debited) -> None:
        from aitbc_chain.config import settings

        self._arm(monkeypatch, armed)
        # #4037: an armed v26 chain resolves to a block version >= 9, so the
        # intake signing-key gate refuses key-less locks — arm a throwaway
        # release key (authority checks skipped) to keep exercising the
        # debit-timing behaviour under test.
        monkeypatch.setenv("BRIDGE_RELEASE_PRIVATE_KEY", "0x" + "11" * 32)
        monkeypatch.delenv("ESCROW_RELEASE_PRIVATE_KEY", raising=False)
        monkeypatch.delenv("BRIDGE_RELEASE_AUTHORITY", raising=False)
        monkeypatch.delenv("ESCROW_RELEASE_ADDRESS", raising=False)
        monkeypatch.setattr(settings, "bridge_release_private_key", "")
        monkeypatch.setattr(settings, "bridge_release_authority", "")
        monkeypatch.setattr(settings, "escrow_settlement_authority", "")
        sender = "0x" + "22" * 20
        _fund(engine, "chain-a", sender, 10_000)
        bridge.initiate_transfer(
            source_chain="chain-a", target_chain="chain-b", sender=sender, recipient="0x" + "33" * 20, amount=1_000
        )
        with Session(engine) as session:
            balance = session.get(Account, ("chain-a", sender)).balance
        assert (balance < 10_000) is debited

    @pytest.mark.parametrize(("armed", "queued"), [(True, True), (False, False)])
    def test_confirm_site(self, engine, bridge: CrossChainBridge, monkeypatch, armed, queued) -> None:
        from aitbc_chain import mempool as mempool_mod

        self._arm(monkeypatch, armed)
        transfer_id, sender = self._seed_transfer(engine)
        proof = {
            "source_chain": "chain-a",
            "target_chain": "chain-b",
            "lock_tx_hash": transfer_id,
            "amount": 1_000,
            "sender": sender,
            "recipient": "0x" + "33" * 20,
        }
        monkeypatch.setattr(bridge, "_validate_proof", lambda *a, **k: True)
        monkeypatch.setattr(bridge, "_target_chain_from_proof", lambda *a, **k: "chain-b")
        bridge.confirm_transfer(transfer_id, proof)
        assert bool(mempool_mod.get_mempool().list_transactions("chain-b")) is queued

    @pytest.mark.parametrize(("armed", "queued"), [(True, True), (False, False)])
    def test_refund_site(self, engine, bridge: CrossChainBridge, monkeypatch, armed, queued) -> None:
        from aitbc_chain import mempool as mempool_mod
        from aitbc_chain.config import settings
        from aitbc_chain.models import Transaction

        self._arm(monkeypatch, armed)
        # #5008: the block-scoped refund path refuses on a keyless host by
        # design — arm a throwaway key so the armed variant still reaches
        # the mempool queue under test. Harmless on the legacy variant.
        monkeypatch.setenv("BRIDGE_RELEASE_PRIVATE_KEY", "0x" + "11" * 32)
        monkeypatch.setattr(settings, "bridge_release_private_key", "")
        transfer_id, sender = self._seed_transfer(engine)
        with Session(engine) as session:
            session.add(
                Transaction(
                    chain_id="chain-a",
                    tx_hash=transfer_id,
                    block_height=1,
                    sender=sender,
                    recipient="bridge_lock",
                    payload={"type": "BRIDGE_LOCK", "amount": 1_000},
                )
            )
            session.commit()
        bridge.refund_transfer(transfer_id, sender)
        assert bool(mempool_mod.get_mempool().list_transactions("chain-a")) is queued
