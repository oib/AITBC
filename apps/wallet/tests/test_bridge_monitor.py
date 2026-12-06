"""Tests for the ETH->AIT bridge monitor."""

from __future__ import annotations

from typing import Any

import pytest

BRIDGE_ADDRESS = "0x09362894C18f7CbCdb85b124ef4c8F63DEC09B32"
OTHER_ADDRESS = "0x1111111111111111111111111111111111111111"

DEPOSIT_TX = {
    "hash": "0x" + "aa" * 32,
    "from": "0x" + "bb" * 20,
    "to": BRIDGE_ADDRESS,
    "value": "0x100",
    "input": "0x",
}

OTHER_TX = {
    "hash": "0x" + "cc" * 32,
    "from": "0x" + "dd" * 20,
    "to": OTHER_ADDRESS,
    "value": "0x50",
    "input": "0x",
}


class FakeResponse:
    def __init__(self, data: Any) -> None:
        self._data = data

    def raise_for_status(self) -> None:
        pass

    def json(self) -> Any:
        return self._data


class FakeClient:
    @staticmethod
    async def post(url: str, **kwargs: Any) -> FakeResponse:
        raise NotImplementedError("Override post in the test")


def _block_for_number(bn: int, txs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "number": hex(bn),
        "hash": "0x" + f"{bn:064x}",
        "transactions": txs or [],
    }


@pytest.fixture
def monitor_env(tmp_path, monkeypatch):
    """Provide a fresh bridge monitor with an isolated fake HTTP client."""
    from wallet_app.bridge import bridge_monitor as monitor

    monkeypatch.setenv("ETH_RPC_URL", "http://test-rpc")
    monkeypatch.setenv("ETH_WALLET_ADDRESS", BRIDGE_ADDRESS)
    monkeypatch.setenv("BRIDGE_ETH_LOOKBACK_BLOCKS", "5")
    monkeypatch.setenv("BRIDGE_ETH_REORG_MARGIN", "2")
    # Legacy window assertions assume tip-inclusive scanning; the
    # confirmation-depth gate has its own pins below.
    monkeypatch.setenv("BRIDGE_CONFIRMATIONS", "0")
    monkeypatch.setattr(monitor, "_LAST_SCANNED_BLOCK", None)
    monkeypatch.setattr(monitor, "_LAST_WINDOW_START", None)
    monkeypatch.setattr(monitor, "ETH_RPC_URL", "http://test-rpc")
    monkeypatch.setattr(monitor, "SharedHttpClient", FakeClient)

    # #3311: the watcher now persists its block cursor in the bridge DB —
    # point it at a scratch DB so tests never touch the default ledger.
    from wallet_app.bridge import bridge_db

    monkeypatch.setattr(bridge_db, "DB_PATH", str(tmp_path / "bridge_deposits.db"))
    bridge_db.init_db()

    yield monitor


class TestGetEthTransactions:
    @pytest.mark.asyncio
    async def test_first_poll_batches_lookback_window(self, monitor_env, monkeypatch):
        monitor = monitor_env
        calls: list[Any] = []

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            calls.append(kwargs.get("json"))
            request = kwargs.get("json")
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x64"})
            if isinstance(request, list):
                results = []
                for payload in request:
                    bn = payload["id"]
                    txs = [DEPOSIT_TX, OTHER_TX] if bn == 100 else []
                    results.append({"jsonrpc": "2.0", "id": bn, "result": _block_for_number(bn, txs)})
                return FakeResponse(results)
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        txs = await monitor.get_eth_transactions(BRIDGE_ADDRESS)

        assert len(txs) == 1
        assert txs[0]["hash"] == DEPOSIT_TX["hash"]

        # One eth_blockNumber + one batched eth_getBlockByNumber.
        assert len(calls) == 2
        assert isinstance(calls[0], dict)
        assert calls[0].get("method") == "eth_blockNumber"
        assert isinstance(calls[1], list)
        assert len(calls[1]) == 5
        assert [p["id"] for p in calls[1]] == [96, 97, 98, 99, 100]

    @pytest.mark.asyncio
    async def test_steady_state_only_scans_new_and_reorg_margin(self, monitor_env, monkeypatch):
        monitor = monitor_env
        calls: list[Any] = []

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            request = kwargs.get("json")
            calls.append(request)
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                # First poll sees 100, second sees 102.
                if monitor._LAST_SCANNED_BLOCK is None:
                    return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x64"})
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x66"})
            if isinstance(request, list):
                results = []
                for payload in request:
                    bn = payload["id"]
                    txs = [DEPOSIT_TX] if bn == 102 else []
                    results.append({"jsonrpc": "2.0", "id": bn, "result": _block_for_number(bn, txs)})
                return FakeResponse(results)
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        # First poll: lookback window 96..100.
        first = await monitor.get_eth_transactions(BRIDGE_ADDRESS)
        assert len(first) == 0
        assert len(calls) == 2
        assert len(calls[1]) == 5

        # Second poll: reorg margin of 2 means start = 99, end = 102.
        second = await monitor.get_eth_transactions(BRIDGE_ADDRESS)
        assert len(second) == 1
        assert second[0]["hash"] == DEPOSIT_TX["hash"]

        assert len(calls) == 4
        assert isinstance(calls[2], dict)
        assert isinstance(calls[3], list)
        assert len(calls[3]) == 4  # 99, 100, 101, 102
        assert [p["id"] for p in calls[3]] == [99, 100, 101, 102]

    @pytest.mark.asyncio
    async def test_empty_range_updates_last_scanned_block(self, monitor_env, monkeypatch):
        monitor = monitor_env

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            request = kwargs.get("json")
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x64"})
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        # Force an empty block range.
        monitor._LAST_SCANNED_BLOCK = 100
        txs = await monitor.get_eth_transactions(BRIDGE_ADDRESS)

        assert txs == []
        assert monitor._LAST_SCANNED_BLOCK == 100

    @pytest.mark.asyncio
    async def test_batch_error_does_not_advance_last_scanned(self, monitor_env, monkeypatch):
        monitor = monitor_env

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            request = kwargs.get("json")
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x64"})
            if isinstance(request, list):
                return FakeResponse([{"jsonrpc": "2.0", "id": 96, "error": {"code": -32000, "message": "boom"}}])
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        txs = await monitor.get_eth_transactions(BRIDGE_ADDRESS)
        assert txs == []
        assert monitor._LAST_SCANNED_BLOCK is None

    @pytest.mark.asyncio
    async def test_falling_behind_scans_every_owed_block_no_clamp(self, monitor_env, monkeypatch):
        """#3311: the lookback clamp is gone — after falling behind, every
        block newer than the cursor is owed (bounded per-poll by
        BRIDGE_ETH_MAX_BLOCKS_PER_POLL, not by lookback)."""
        monitor = monitor_env
        calls: list[Any] = []

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            request = kwargs.get("json")
            calls.append(request)
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x6e"})
            if isinstance(request, list):
                results = []
                for payload in request:
                    bn = payload["id"]
                    results.append({"jsonrpc": "2.0", "id": bn, "result": _block_for_number(bn)})
                return FakeResponse(results)
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        # Last scanned was block 60, node now at 110: start = 60-2+1 = 59,
        # scan_end = min(110, 59+500-1) = 110 -> the whole owed range.
        monitor._LAST_SCANNED_BLOCK = 60

        await monitor.get_eth_transactions(BRIDGE_ADDRESS)

        batch = calls[1]
        assert isinstance(batch, list)
        assert [p["id"] for p in batch] == list(range(59, 111))
        assert monitor._LAST_SCANNED_BLOCK == 110


class TestConfirmationDepthGate:
    """#2862: the embedded deposit monitor must not scan/mint from tip blocks —
    the dedicated bridge-monitor buries the head by BRIDGE_CONFIRMATIONS."""

    @pytest.mark.asyncio
    async def test_tip_blocks_excluded_until_confirmed(self, monitor_env, monkeypatch):
        monitor = monitor_env
        monkeypatch.setenv("BRIDGE_CONFIRMATIONS", "3")
        calls: list[Any] = []

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            request = kwargs.get("json")
            calls.append(request)
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x64"})  # head=100
            if isinstance(request, list):
                results = []
                for payload in request:
                    bn = payload["id"]
                    # A deposit sitting in an unconfirmed tip block.
                    txs = [DEPOSIT_TX] if bn >= 98 else []
                    results.append({"jsonrpc": "2.0", "id": bn, "result": _block_for_number(bn, txs)})
                return FakeResponse(results)
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        txs = await monitor.get_eth_transactions(BRIDGE_ADDRESS)

        # confirmed_head = 100 - 3 = 97; lookback 5 -> scan 93..97 only.
        batch = calls[1]
        assert isinstance(batch, list)
        assert [p["id"] for p in batch] == [93, 94, 95, 96, 97]
        assert txs == []  # tip deposits (98..100) never reach process_transaction
        assert monitor._LAST_SCANNED_BLOCK == 97

    @pytest.mark.asyncio
    async def test_confirmed_deposit_still_found(self, monitor_env, monkeypatch):
        monitor = monitor_env
        monkeypatch.setenv("BRIDGE_CONFIRMATIONS", "3")

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            request = kwargs.get("json")
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x64"})
            if isinstance(request, list):
                results = []
                for payload in request:
                    bn = payload["id"]
                    txs = [DEPOSIT_TX] if bn == 95 else []
                    results.append({"jsonrpc": "2.0", "id": bn, "result": _block_for_number(bn, txs)})
                return FakeResponse(results)
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        txs = await monitor.get_eth_transactions(BRIDGE_ADDRESS)
        assert [t["hash"] for t in txs] == [DEPOSIT_TX["hash"]]

    @pytest.mark.asyncio
    async def test_steady_state_cursor_tracks_confirmed_head(self, monitor_env, monkeypatch):
        """Second poll: head advanced to 103 -> confirmed 100; cursor was 97,
        so the reorg margin rescans 96..100 — blocks 98..100 enter scope only
        once buried 3 deep."""
        monitor = monitor_env
        monkeypatch.setenv("BRIDGE_CONFIRMATIONS", "3")
        heads = iter(["0x64", "0x67"])  # 100 then 103
        calls: list[Any] = []

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            request = kwargs.get("json")
            calls.append(request)
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": next(heads)})
            if isinstance(request, list):
                results = []
                for payload in request:
                    bn = payload["id"]
                    txs = [DEPOSIT_TX] if bn == 99 else []
                    results.append({"jsonrpc": "2.0", "id": bn, "result": _block_for_number(bn, txs)})
                return FakeResponse(results)
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        await monitor.get_eth_transactions(BRIDGE_ADDRESS)
        assert monitor._LAST_SCANNED_BLOCK == 97

        txs = await monitor.get_eth_transactions(BRIDGE_ADDRESS)
        # start = 97 - 2 + 1 = 96; confirmed_head = 103 - 3 = 100 -> 96..100
        batch = calls[3]
        assert isinstance(batch, list)
        assert [p["id"] for p in batch] == [96, 97, 98, 99, 100]
        # The deposit at block 99 is now 4 deep — admitted.
        assert [t["hash"] for t in txs] == [DEPOSIT_TX["hash"]]
        assert monitor._LAST_SCANNED_BLOCK == 100


class TestDepositCursorPersistence:
    """#3311: the scan cursor is persisted, missing/null batch results hold
    it, and backlog is chunked instead of clamped away."""

    @pytest.mark.asyncio
    async def test_persisted_cursor_used_on_cold_start(self, monitor_env, monkeypatch):
        """A restart (_LAST_SCANNED_BLOCK=None) resumes from the persisted
        cursor — blocks below it are not rescanned, blocks above are owed."""
        from wallet_app.bridge import bridge_db

        monitor = monitor_env
        bridge_db.set_deposit_scan_cursor(60)
        calls: list[Any] = []

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            request = kwargs.get("json")
            calls.append(request)
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x6e"})
            if isinstance(request, list):
                return FakeResponse([{"jsonrpc": "2.0", "id": p["id"], "result": _block_for_number(p["id"])} for p in request])
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        await monitor.get_eth_transactions(BRIDGE_ADDRESS)

        batch = calls[1]
        assert isinstance(batch, list)
        # persisted 60 - margin 2 + 1 = 59 .. confirmed head 110
        assert [p["id"] for p in batch] == list(range(59, 111))
        assert monitor._LAST_SCANNED_BLOCK == 110
        assert bridge_db.get_deposit_scan_cursor() == 110

    @pytest.mark.asyncio
    async def test_null_block_result_holds_cursor(self, monitor_env, monkeypatch):
        """result:null is an error, not an empty block — the cursor must
        not advance past a block the node failed to produce."""
        from wallet_app.bridge import bridge_db

        monitor = monitor_env

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            request = kwargs.get("json")
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x64"})
            if isinstance(request, list):
                return FakeResponse(
                    [
                        {"jsonrpc": "2.0", "id": p["id"], "result": None if p["id"] == 98 else _block_for_number(p["id"])}
                        for p in request
                    ]
                )
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        txs = await monitor.get_eth_transactions(BRIDGE_ADDRESS)
        assert txs == []
        assert monitor._LAST_SCANNED_BLOCK is None
        assert bridge_db.get_deposit_scan_cursor() is None

    @pytest.mark.asyncio
    async def test_missing_batch_item_holds_cursor(self, monitor_env, monkeypatch):
        """A block absent from the batch reply is an error too."""
        from wallet_app.bridge import bridge_db

        monitor = monitor_env

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            request = kwargs.get("json")
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x64"})
            if isinstance(request, list):
                # Drop block 98's response entirely.
                return FakeResponse(
                    [{"jsonrpc": "2.0", "id": p["id"], "result": _block_for_number(p["id"])} for p in request if p["id"] != 98]
                )
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        txs = await monitor.get_eth_transactions(BRIDGE_ADDRESS)
        assert txs == []
        assert monitor._LAST_SCANNED_BLOCK is None
        assert bridge_db.get_deposit_scan_cursor() is None

    @pytest.mark.asyncio
    async def test_backlog_chunked_oldest_first(self, monitor_env, monkeypatch):
        """A backlog deeper than the per-poll cap scans the OLDEST chunk
        and advances the cursor only that far — nothing is skipped."""
        from wallet_app.bridge import bridge_db

        monitor = monitor_env
        monkeypatch.setenv("BRIDGE_ETH_MAX_BLOCKS_PER_POLL", "5")
        calls: list[Any] = []

        async def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            request = kwargs.get("json")
            calls.append(request)
            if isinstance(request, dict) and request.get("method") == "eth_blockNumber":
                return FakeResponse({"jsonrpc": "2.0", "id": 0, "result": "0x6e"})
            if isinstance(request, list):
                return FakeResponse([{"jsonrpc": "2.0", "id": p["id"], "result": _block_for_number(p["id"])} for p in request])
            return FakeResponse({})

        monkeypatch.setattr(FakeClient, "post", staticmethod(fake_post))  # type: ignore[arg-type]

        monitor._LAST_SCANNED_BLOCK = 50
        await monitor.get_eth_transactions(BRIDGE_ADDRESS)

        batch = calls[1]
        assert isinstance(batch, list)
        # start = 50-2+1 = 49; cap 5 -> scan_end = 53 -> ids 49..53 only.
        assert [p["id"] for p in batch] == [49, 50, 51, 52, 53]
        assert monitor._LAST_SCANNED_BLOCK == 53
        assert bridge_db.get_deposit_scan_cursor() == 53

        # Next poll resumes at 53 - 2 + 1 = 52 — the margin overlap rescan.
        await monitor.get_eth_transactions(BRIDGE_ADDRESS)
        batch2 = calls[3]
        assert isinstance(batch2, list)
        assert [p["id"] for p in batch2] == [52, 53, 54, 55, 56]
        assert monitor._LAST_SCANNED_BLOCK == 56


class TestProcessTransactionOutcomes:
    """#3311: every seen deposit ends recorded, failed, or retried — never
    silently dropped past the cursor."""

    DEPOSIT_VALUE = "0x38d7ea4c68000"  # 0.01 ETH — above MIN_ETH_DEPOSIT

    def _tx(self, tx_hash: str, **over):
        tx = dict(DEPOSIT_TX)
        tx["hash"] = tx_hash
        tx["value"] = self.DEPOSIT_VALUE
        tx.update(over)
        return tx

    def _wire_poll(self, monitor_env, monkeypatch):
        monitor = monitor_env
        monkeypatch.setattr(monitor, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(monitor, "DEPOSIT_MONITOR_ENABLED", True)
        monkeypatch.setattr(monitor, "ETH_WALLET_ADDRESS", BRIDGE_ADDRESS)
        return monitor

    @pytest.mark.asyncio
    async def test_price_failure_holds_cursor_no_row(self, monitor_env, monkeypatch):
        """calculate_ait_amount -> None is transient: no row, 'error'
        outcome, and poll_once rolls the cursor back to rescan next poll."""
        from wallet_app.bridge import bridge_db

        monitor = self._wire_poll(monitor_env, monkeypatch)
        monitor._LAST_SCANNED_BLOCK = 100
        bridge_db.set_deposit_scan_cursor(100)
        tx = self._tx("0x" + "e" * 64)

        async def _scan(address):
            # Simulate the scan having advanced the cursor.
            monitor._LAST_SCANNED_BLOCK = 200
            bridge_db.set_deposit_scan_cursor(200)
            return [tx]

        async def _no_price(amount_eth):
            return None

        monkeypatch.setattr(monitor, "get_eth_transactions", _scan)
        monkeypatch.setattr(monitor, "calculate_ait_amount", _no_price)

        # Keep auto-mint inert — it is never reached on this path.
        async def _no_mint(*a, **kw):
            return None

        monkeypatch.setattr(monitor, "_maybe_auto_mint", _no_mint)

        summary = await monitor.poll_once()

        assert summary["cursor_held"] is True
        assert summary["recorded"] == 0
        assert monitor._LAST_SCANNED_BLOCK == 100
        assert bridge_db.get_deposit_scan_cursor() == 100
        assert bridge_db.get_deposit_by_tx_hash(tx["hash"]) is None

    @pytest.mark.asyncio
    async def test_fresh_watcher_error_holds_window_start(self, monitor_env, monkeypatch):
        """#4235: brand-new watcher (no memory or persisted cursor) whose
        first-poll deposit errors must hold the WINDOW START — not None.
        Holding None deleted the persisted cursor, so the next poll
        re-bootstrapped at the new head and the lookback window slid off
        the errored deposit forever."""
        from wallet_app.bridge import bridge_db

        monitor = self._wire_poll(monitor_env, monkeypatch)
        # Truly fresh: no memory cursor, empty scratch DB -> no persisted.
        assert monitor._LAST_SCANNED_BLOCK is None
        assert bridge_db.get_deposit_scan_cursor() is None
        tx = self._tx("0x" + "a" * 64)

        async def _scan(address):
            # The real scan advanced the cursor to the window end and
            # recorded the owed window start (block 96 this poll).
            monitor._LAST_SCANNED_BLOCK = 200
            monitor._LAST_WINDOW_START = 96
            bridge_db.set_deposit_scan_cursor(200)
            return [tx]

        async def _no_price(amount_eth):
            return None

        async def _no_mint(*a, **kw):
            return None

        monkeypatch.setattr(monitor, "get_eth_transactions", _scan)
        monkeypatch.setattr(monitor, "calculate_ait_amount", _no_price)
        monkeypatch.setattr(monitor, "_maybe_auto_mint", _no_mint)

        summary = await monitor.poll_once()

        assert summary["cursor_held"] is True
        # The hold is the block BEFORE the window start — the errored
        # range stays owed, in memory and persisted.
        assert monitor._LAST_SCANNED_BLOCK == 95
        assert bridge_db.get_deposit_scan_cursor() == 95
        # Next poll's window start reaches back over block 96 (margin 2).
        assert monitor._scan_window_start(confirmed_head=202, lookback=5, reorg_margin=2) == 94

    @pytest.mark.asyncio
    async def test_fresh_watcher_hold_then_successful_rescan_records(self, monitor_env, monkeypatch):
        """#4235 end-to-end: after the hold, the next poll rescans the
        window and the previously-errored deposit ledgers 'pending'."""
        from wallet_app.bridge import bridge_db

        monitor = self._wire_poll(monitor_env, monkeypatch)
        tx = self._tx("0x" + "b" * 64, input="0x" + "22" * 20)

        price_calls = []

        async def _price(amount_eth):
            price_calls.append(amount_eth)
            if len(price_calls) == 1:
                return None  # first poll: price-feed outage
            from decimal import Decimal as D

            return D("100")

        minted = []

        async def _scan(address):
            monitor._LAST_SCANNED_BLOCK = 200
            if monitor._LAST_WINDOW_START is None:
                monitor._LAST_WINDOW_START = 96
            bridge_db.set_deposit_scan_cursor(200)
            return [tx]

        async def _mint(deposit_id, recipient, amount_ait):
            minted.append(deposit_id)

        monkeypatch.setattr(monitor, "get_eth_transactions", _scan)
        monkeypatch.setattr(monitor, "calculate_ait_amount", _price)
        monkeypatch.setattr(monitor, "_maybe_auto_mint", _mint)

        first = await monitor.poll_once()
        assert first["cursor_held"] is True
        assert bridge_db.get_deposit_by_tx_hash(tx["hash"]) is None

        second = await monitor.poll_once()
        assert second["cursor_held"] is False
        assert second["recorded"] == 1
        row = bridge_db.get_deposit_by_tx_hash(tx["hash"])
        assert row is not None and row["status"] == "pending"
        assert len(minted) == 1

    @pytest.mark.asyncio
    async def test_unresolvable_recipient_records_failed_row(self, monitor_env, monkeypatch):
        """No parseable recipient in tx data (#3312: the WALLET_ADDRESS
        fallback is gone): the deposit is ledgered 'failed' — visible for
        reconcile — and the cursor advances (nothing is owed a retry)."""
        from wallet_app.bridge import bridge_db

        monitor = self._wire_poll(monitor_env, monkeypatch)
        monitor._LAST_SCANNED_BLOCK = 100
        bridge_db.set_deposit_scan_cursor(100)
        tx = self._tx("0x" + "f" * 64, input="0x")

        async def _scan(address):
            monitor._LAST_SCANNED_BLOCK = 200
            bridge_db.set_deposit_scan_cursor(200)
            return [tx]

        async def _price(amount_eth):
            from decimal import Decimal as D

            return D("100")

        monkeypatch.setattr(monitor, "get_eth_transactions", _scan)
        monkeypatch.setattr(monitor, "calculate_ait_amount", _price)

        summary = await monitor.poll_once()

        assert summary["cursor_held"] is False
        row = bridge_db.get_deposit_by_tx_hash(tx["hash"])
        assert row is not None
        assert row["status"] == "failed"
        conn = bridge_db._connect_db()
        try:
            err = conn.execute("SELECT error_message FROM eth_deposits WHERE tx_hash = ?", (tx["hash"],)).fetchone()
        finally:
            conn.close()
        assert err is not None and "recipient" in err[0]
        # Cursor stays advanced — the failed row dedupes on rescan.
        assert monitor._LAST_SCANNED_BLOCK == 200
        assert bridge_db.get_deposit_scan_cursor() == 200

    @pytest.mark.asyncio
    async def test_recorded_deposit_keeps_cursor_advanced(self, monitor_env, monkeypatch):
        """Happy path control: a recorded deposit lets the cursor advance."""
        from wallet_app.bridge import bridge_db

        monitor = self._wire_poll(monitor_env, monkeypatch)
        monitor._LAST_SCANNED_BLOCK = 100
        bridge_db.set_deposit_scan_cursor(100)
        # #3312: no WALLET_ADDRESS fallback — the recipient must come from
        # the tx input (raw 20-byte address here).
        tx = self._tx("0x" + "1" * 64, input="0x" + "22" * 20)

        minted = []

        async def _scan(address):
            monitor._LAST_SCANNED_BLOCK = 200
            bridge_db.set_deposit_scan_cursor(200)
            return [tx]

        async def _price(amount_eth):
            from decimal import Decimal as D

            return D("100")

        async def _mint(deposit_id, recipient, amount_ait):
            minted.append(deposit_id)

        monkeypatch.setattr(monitor, "get_eth_transactions", _scan)
        monkeypatch.setattr(monitor, "calculate_ait_amount", _price)
        monkeypatch.setattr(monitor, "_maybe_auto_mint", _mint)

        summary = await monitor.poll_once()

        assert summary["cursor_held"] is False
        assert summary["recorded"] == 1
        row = bridge_db.get_deposit_by_tx_hash(tx["hash"])
        assert row is not None
        assert row["status"] == "pending"
        assert len(minted) == 1
        assert monitor._LAST_SCANNED_BLOCK == 200


class TestDepositRecipientAndFundingSources:
    """#3312: no WALLET_ADDRESS fallback — absent/unparseable recipient
    ledgers 'failed' with ALERT; BRIDGE_FUNDING_SOURCES top-ups are
    terminal, never minted."""

    DEPOSIT_VALUE = "0x38d7ea4c68000"  # 0.01 ETH

    def _wire(self, monitor_env, monkeypatch):
        monitor = monitor_env
        monkeypatch.setattr(monitor, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(monitor, "DEPOSIT_MONITOR_ENABLED", True)
        monkeypatch.setattr(monitor, "ETH_WALLET_ADDRESS", BRIDGE_ADDRESS)
        return monitor

    def _tx(self, tx_hash: str, **over):
        tx = dict(DEPOSIT_TX)
        tx["hash"] = tx_hash
        tx["value"] = self.DEPOSIT_VALUE
        tx.update(over)
        return tx

    async def _run_poll(self, monitor, monkeypatch, tx):

        async def _scan(address):
            return [tx]

        async def _price(amount_eth):
            from decimal import Decimal as D

            return D("100")

        minted = []

        async def _mint(deposit_id, recipient, amount_ait):
            minted.append(deposit_id)

        monkeypatch.setattr(monitor, "get_eth_transactions", _scan)
        monkeypatch.setattr(monitor, "calculate_ait_amount", _price)
        monkeypatch.setattr(monitor, "_maybe_auto_mint", _mint)
        summary = await monitor.poll_once()
        return summary, minted

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_input",
        [
            "0x",  # absent
            "0x" + "00" * 12 + "22" * 20,  # 32-byte ABI-padded address
            "0x" + "22" * 20 + "00" * 12,  # NUL-padded tail
            "0x" + ("ait1" + "q" * 36).encode().hex(),  # legacy ait1… string
        ],
        ids=["absent", "abi-padded", "nul-padded", "legacy-ait1"],
    )
    async def test_unparseable_recipient_fails_closed(self, monitor_env, monkeypatch, bad_input):
        """Every 'not understood' recipient shape lands 'failed' — never
        the operator wallet, never minted."""
        from wallet_app.bridge import bridge_db

        monitor = self._wire(monitor_env, monkeypatch)
        tx = self._tx("0x" + "a" * 64, input=bad_input)

        summary, minted = await self._run_poll(monitor, monkeypatch, tx)

        assert summary["cursor_held"] is False
        assert minted == []
        row = bridge_db.get_deposit_by_tx_hash(tx["hash"])
        assert row is not None
        assert row["status"] == "failed"

    @pytest.mark.asyncio
    async def test_funding_source_recorded_failed_never_minted(self, monitor_env, monkeypatch):
        """A BRIDGE_FUNDING_SOURCES sender's inflow is a float top-up:
        terminal 'failed' row with the reason, no pricing, no mint — even
        with no recipient data and below the dust floor."""
        from wallet_app.bridge import bridge_db

        monitor = self._wire(monitor_env, monkeypatch)
        funder = "0x" + "f" * 40
        monkeypatch.setattr(monitor, "_FUNDING_SOURCES", frozenset({funder.lower()}))
        priced = []

        async def _price(amount_eth):
            priced.append(amount_eth)
            from decimal import Decimal as D

            return D("100")

        tx = self._tx("0x" + "b" * 64, **{"from": funder, "input": "0x", "value": "0x1"})  # 1 wei — below dust

        async def _scan(address):
            return [tx]

        async def _mint(*a, **kw):
            raise AssertionError("funding top-up must never mint")

        monkeypatch.setattr(monitor, "get_eth_transactions", _scan)
        monkeypatch.setattr(monitor, "calculate_ait_amount", _price)
        monkeypatch.setattr(monitor, "_maybe_auto_mint", _mint)

        summary = await monitor.poll_once()

        assert summary["cursor_held"] is False
        assert priced == []  # never priced — terminal before the price call
        row = bridge_db.get_deposit_by_tx_hash(tx["hash"])
        assert row is not None
        assert row["status"] == "failed"
        conn = bridge_db._connect_db()
        try:
            err = conn.execute("SELECT error_message FROM eth_deposits WHERE tx_hash = ?", (tx["hash"],)).fetchone()
        finally:
            conn.close()
        assert err is not None and "funding source" in err[0]

    @pytest.mark.asyncio
    async def test_non_funding_sender_unaffected(self, monitor_env, monkeypatch):
        """Control: same tx shape from a non-allowlisted sender with a
        parseable recipient still records 'pending'."""
        from wallet_app.bridge import bridge_db

        monitor = self._wire(monitor_env, monkeypatch)
        monkeypatch.setattr(monitor, "_FUNDING_SOURCES", frozenset({"0x" + "e" * 40}))
        tx = self._tx("0x" + "c" * 64, input="0x" + "22" * 20)

        summary, minted = await self._run_poll(monitor, monkeypatch, tx)

        assert summary["recorded"] == 1
        assert len(minted) == 1
        row = bridge_db.get_deposit_by_tx_hash(tx["hash"])
        assert row["status"] == "pending"
