"""#1975 wallet-side pin — ambiguous auto-mint submit must never re-pend.

Once the genesis TRANSFER POST is attempted, ReadTimeout/5xx/"no tx hash"
can all fire AFTER the chain accepted the transaction. Reverting the row
to 'pending' lets get_pending_deposits re-pick it and mint a second time.
The row must park at 'failed' for operator reconcile; only failures where
nothing was sent (pre-connect) may re-pend.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import httpx
import pytest


class _ChainClient:
    """SharedHttpClient fake routing by URL: account view, mempool,
    sealed-tx lookup, and per-hash seal status — all scripted."""

    account: dict = {"nonce": 0, "balance": 10**30}
    mempool_txs: list = []
    sealed_txs: list = []
    tx_status: dict = {}

    @staticmethod
    async def get(url, **kwargs):
        if "/rpc/account/" in url:
            return _Resp(_ChainClient.account)
        if url.endswith("/mempool"):
            return _Resp({"transactions": list(_ChainClient.mempool_txs)})
        if "/rpc/transactions" in url:
            return _Resp(list(_ChainClient.sealed_txs))
        if "/rpc/transaction/" in url:
            tx_hash = url.rsplit("/", 1)[-1]
            entry = _ChainClient.tx_status.get(tx_hash)
            if entry is None:
                return _Resp({}, status_code=404)
            return _Resp(entry, status_code=200)
        return _Resp({})


@pytest.fixture(autouse=True)
def _reset_chain_client():
    _ChainClient.account = {"nonce": 0, "balance": 10**30}
    _ChainClient.mempool_txs = []
    _ChainClient.sealed_txs = []
    _ChainClient.tx_status = {}


class _Resp:
    def __init__(self, data, status_code: int = 200):
        self._data = data
        self.status_code = status_code

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class _NonceClient:
    """nonce-0 answer for the account reads — extended (#5092 case 6) to
    route the restore scan endpoints at a legitimately empty chain so the
    scan executes for real rather than failing closed on a malformed body."""

    @staticmethod
    async def get(url, **kwargs):
        if "/rpc/mempool" in url:
            return _Resp({"transactions": []})
        if "/rpc/transactions" in url:
            return _Resp([])
        return _Resp({"nonce": 0})


class _PostClient:
    """Fake httpx.AsyncClient: __aenter__ returns self, post() is scripted."""

    outcome: object = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        outcome = type(self).outcome
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _arm(monkeypatch, tmp_path: Path, post_outcome):
    from wallet_app.bridge import bridge_db
    from wallet_app.bridge import bridge_monitor as bm

    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
    bridge_db.init_db()

    recipient = "0x" + "d" * 40
    deposit_id = bridge_db.insert_deposit("0xeth1", "0xfrom", Decimal("1"), Decimal("100"), recipient=recipient)

    monkeypatch.setattr(bm, "SharedHttpClient", _NonceClient)
    monkeypatch.setattr(bm, "GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setattr(bm, "GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setattr(bm, "BLOCKCHAIN_RPC_URL", "http://test-rpc")
    monkeypatch.setenv("CHAIN_ID", "test-chain")

    class Scripted(_PostClient):
        outcome = post_outcome

    monkeypatch.setattr(bm.httpx, "AsyncClient", Scripted)
    return bm, bridge_db, deposit_id, recipient


@pytest.mark.asyncio
async def test_read_timeout_parks_failed_not_pending(tmp_path: Path, monkeypatch):
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, httpx.ReadTimeout("slow"))

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] == "failed"
    assert deposit_id not in {d["id"] for d in bridge_db.get_pending_deposits()}


@pytest.mark.asyncio
async def test_http_5xx_parks_failed_not_pending(tmp_path: Path, monkeypatch):
    bm, bridge_db, deposit_id, recipient = _arm(
        monkeypatch,
        tmp_path,
        httpx.HTTPStatusError(
            "server error",
            request=httpx.Request("POST", "http://test-rpc/rpc/transaction"),
            response=httpx.Response(503),
        ),
    )

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] == "failed"


@pytest.mark.asyncio
async def test_no_tx_hash_parks_failed_not_pending(tmp_path: Path, monkeypatch):
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({}))

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] == "failed"


@pytest.mark.asyncio
async def test_connect_error_reverts_pending(tmp_path: Path, monkeypatch):
    """Pre-connect failure sent nothing — safe to re-pend for retry."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, httpx.ConnectError("refused"))

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] == "pending"
    assert deposit_id in {d["id"] for d in bridge_db.get_pending_deposits()}


@pytest.mark.asyncio
async def test_pre_submit_error_reverts_pending(tmp_path: Path, monkeypatch):
    """Signing failure happens before any POST — safe to re-pend."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({"transaction_hash": "0x1"}))
    monkeypatch.setattr(bm, "GENESIS_WALLET_PRIVATE_KEY", "0xnot-hex")

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] == "pending"


class _RecordingPostClient(_PostClient):
    """Captures the submitted tx_payload for payload-shape pins."""

    posted: list[dict] = []

    async def post(self, url, **kwargs):
        type(self).posted.append(kwargs.get("json") or {})
        return await super().post(url, **kwargs)


@pytest.mark.asyncio
async def test_payload_carries_deposit_id_and_hash_recorded_pre_completed(tmp_path: Path, monkeypatch):
    """#3310: the auto-mint TRANSFER must carry payload.deposit_id (the CLI
    resume guard's on-chain binding) and the submitted hash must land on
    the row while it is still 'verified' — a stop before the completed
    write must not leave a paid deposit the CLI would pay again."""
    from aitbc_cli.commands.market import exchange as cli_exchange

    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, None)

    class _Rec(_RecordingPostClient):
        outcome = _Resp({"transaction_hash": "0x" + "ab" * 32})

    _Rec.posted = []
    monkeypatch.setattr(bm.httpx, "AsyncClient", _Rec)

    real_update = bm.update_deposit_status

    def _lose_completed(dep_id, status, **kw):
        if status == "completed":
            return False  # the completed write never lands — row stays 'verified'
        return real_update(dep_id, status, **kw)

    monkeypatch.setattr(bm, "update_deposit_status", _lose_completed)

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    assert len(_Rec.posted) == 1
    assert _Rec.posted[0]["payload"]["deposit_id"] == deposit_id

    row = bridge_db.get_deposit_by_id(deposit_id)
    # #4407: post-submit the row sits 'minting' (the single-writer claim)
    # with the hash recorded — 'completed' is still the drain's write.
    assert row["status"] == "minting"
    assert row["ait_tx_hash"] == "0x" + "ab" * 32

    # The CLI resume guard's first branch reads the recorded hash — the
    # resumed mint-ait adopts this transfer instead of paying twice.
    assert cli_exchange._prior_mint_tx_hash(row, "0xsender", None, "http://unused") == "0x" + "ab" * 32


@pytest.mark.asyncio
async def test_post_submit_row_stays_verified_until_seal(tmp_path: Path, monkeypatch):
    """#3314: after broadcast the row is mint-in-flight ('minting' since
    #4407) + hash — NEVER 'completed' on mempool admission. The drain
    owns the completed write and only fires on a confirmed seal."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({"transaction_hash": "0x" + "cd" * 32}))

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] == "minting"
    assert row["ait_tx_hash"] == "0x" + "cd" * 32
    assert row.get("completed_at") in (None, "")


class TestSealSettlementDrain:
    """#3314 — 'completed' requires a confirmed seal; the drain settles
    'verified' rows each poll."""

    def _verified_row(self, bridge_db, deposit_id, tx_hash):
        assert bridge_db.update_deposit_status(deposit_id, "verified", expected_statuses={"pending"})
        bridge_db.update_deposit_tx_hash(deposit_id, tx_hash, expected_statuses={"verified"})

    @pytest.mark.asyncio
    async def test_confirmed_seal_completes(self, tmp_path: Path, monkeypatch):
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({}))
        tx_hash = "0x" + "11" * 32
        self._verified_row(bridge_db, deposit_id, tx_hash)
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        _ChainClient.tx_status = {tx_hash: {"status": "confirmed", "block_height": 42}}

        counts = await bm._drain_verified_mints()

        assert counts["completed"] == 1
        row = bridge_db.get_deposit_by_id(deposit_id)
        assert row["status"] == "completed"
        assert row["completed_at"]

    @pytest.mark.asyncio
    async def test_pending_seal_stays_verified(self, tmp_path: Path, monkeypatch):
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({}))
        tx_hash = "0x" + "22" * 32
        self._verified_row(bridge_db, deposit_id, tx_hash)
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        _ChainClient.tx_status = {tx_hash: {"status": "pending"}}

        counts = await bm._drain_verified_mints()

        assert counts["pending"] == 1
        assert bridge_db.get_deposit_by_id(deposit_id)["status"] == "verified"

    @pytest.mark.asyncio
    async def test_404_stays_verified(self, tmp_path: Path, monkeypatch):
        """A hash the node cannot find (evicted or never indexed) is NOT
        payment — the row stays 'verified' for the stranded alert."""
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({}))
        self._verified_row(bridge_db, deposit_id, "0x" + "33" * 32)
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        _ChainClient.tx_status = {}

        counts = await bm._drain_verified_mints()

        assert counts["pending"] == 1
        assert bridge_db.get_deposit_by_id(deposit_id)["status"] == "verified"

    @pytest.mark.asyncio
    async def test_rejected_seal_parks_failed(self, tmp_path: Path, monkeypatch):
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({}))
        tx_hash = "0x" + "44" * 32
        self._verified_row(bridge_db, deposit_id, tx_hash)
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        _ChainClient.tx_status = {tx_hash: {"status": "rejected"}}

        counts = await bm._drain_verified_mints()

        assert counts["failed"] == 1
        assert bridge_db.get_deposit_by_id(deposit_id)["status"] == "failed"

    @pytest.mark.asyncio
    async def test_missing_hash_resolved_by_deposit_id_tag(self, tmp_path: Path, monkeypatch):
        """A 'verified' row whose best-effort hash write never landed is
        found on-chain by its payload.deposit_id tag, hashed, and settled."""
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({}))
        assert bridge_db.update_deposit_status(deposit_id, "verified", expected_statuses={"pending"})
        tx_hash = "0x" + "55" * 32
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        _ChainClient.sealed_txs = [
            {"tx_hash": tx_hash, "payload": {"deposit_id": deposit_id}},
            {"tx_hash": "0xother", "payload": {"deposit_id": "deposit_other"}},
        ]
        _ChainClient.tx_status = {tx_hash: {"status": "confirmed", "block_height": 7}}

        counts = await bm._drain_verified_mints()

        assert counts["completed"] == 1
        row = bridge_db.get_deposit_by_id(deposit_id)
        assert row["status"] == "completed"
        assert row["ait_tx_hash"] == tx_hash

    @pytest.mark.asyncio
    async def test_missing_hash_no_chain_match_stays_verified(self, tmp_path: Path, monkeypatch):
        """No recorded hash AND no on-chain tag match → 'verified' stays:
        re-minting on an unproven absence is the double-pay the lane
        exists to prevent."""
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({}))
        assert bridge_db.update_deposit_status(deposit_id, "verified", expected_statuses={"pending"})
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        _ChainClient.sealed_txs = []
        _ChainClient.tx_status = {}

        counts = await bm._drain_verified_mints()

        assert counts["pending"] == 1
        row = bridge_db.get_deposit_by_id(deposit_id)
        assert row["status"] == "verified"
        assert not row.get("ait_tx_hash")


class TestMintCaps:
    """#3314 — BRIDGE_MAX_PAYOUT_* caps mirror the monitor's #2828 policy."""

    @pytest.mark.asyncio
    async def test_absolute_cap_refuses_before_submit(self, tmp_path: Path, monkeypatch):
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({"transaction_hash": "0x1"}))
        monkeypatch.setattr(bm, "_MINT_MAX_PAYOUT_AIT", Decimal("50"))
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        _ChainClient.account = {"nonce": 0, "balance": 10**30}

        await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

        row = bridge_db.get_deposit_by_id(deposit_id)
        assert row["status"] == "failed"
        assert not row.get("ait_tx_hash")

    @pytest.mark.asyncio
    async def test_fraction_cap_counts_committed_rows(self, tmp_path: Path, monkeypatch):
        """Balance 1000 AIT-units-scale, fraction 0.5, one other 'pending'
        row already committed — the candidate must fit in what remains."""
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({"transaction_hash": "0x1"}))
        monkeypatch.setattr(bm, "_MINT_MAX_PAYOUT_AIT", None)
        monkeypatch.setattr(bm, "_MINT_MAX_PAYOUT_FRACTION", Decimal("0.5"))
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        from aitbc.utils import ait_to_units

        _ChainClient.account = {"nonce": 0, "balance": ait_to_units(Decimal("1000"))}
        # A second pending deposit commits 900 AIT of the float.
        bridge_db.insert_deposit("0xeth-other", "0xfrom2", Decimal("1"), Decimal("900"))

        await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

        # available = 1000 - 900 - fee ≈ 99.x AIT; cap ≈ 49.x < 100 → refused
        assert bridge_db.get_deposit_by_id(deposit_id)["status"] == "failed"

    @pytest.mark.asyncio
    async def test_fraction_cap_passes_with_headroom(self, tmp_path: Path, monkeypatch):
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({"transaction_hash": "0x1"}))
        monkeypatch.setattr(bm, "_MINT_MAX_PAYOUT_AIT", None)
        monkeypatch.setattr(bm, "_MINT_MAX_PAYOUT_FRACTION", Decimal("0.5"))
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        from aitbc.utils import ait_to_units

        _ChainClient.account = {"nonce": 0, "balance": ait_to_units(Decimal("10000"))}

        await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

        # cap ≈ 5000 AIT — the mint proceeds to 'minting' awaiting seal.
        assert bridge_db.get_deposit_by_id(deposit_id)["status"] == "minting"

    @pytest.mark.asyncio
    async def test_balance_unknown_absolute_cap_still_binds(self, tmp_path: Path, monkeypatch):
        """No balance field → fraction unevaluated, but BRIDGE_MAX_PAYOUT_AIT
        still refuses an oversized mint (monitor fail-open rule)."""
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({"transaction_hash": "0x1"}))
        monkeypatch.setattr(bm, "_MINT_MAX_PAYOUT_AIT", Decimal("50"))
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        _ChainClient.account = {"nonce": 0}  # no balance

        await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

        assert bridge_db.get_deposit_by_id(deposit_id)["status"] == "failed"

    @pytest.mark.asyncio
    async def test_committed_sum_excludes_self(self, tmp_path: Path, monkeypatch):
        """The row being evaluated must not count against its own cap —
        the monitor's exclude_tx_hash rule."""
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({"transaction_hash": "0x1"}))
        monkeypatch.setattr(bm, "_MINT_MAX_PAYOUT_AIT", None)
        monkeypatch.setattr(bm, "_MINT_MAX_PAYOUT_FRACTION", Decimal("0.5"))
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        from aitbc.utils import ait_to_units

        # Float 250 AIT: self excluded → available ≈ 249.99, cap ≈ 124.99
        # ≥ 100 → proceeds. If the row counted itself, committed=100 →
        # available ≈ 149.99, cap ≈ 74.99 < 100 → refused. The assertion
        # only passes when the self-exclusion holds.
        _ChainClient.account = {"nonce": 0, "balance": ait_to_units(Decimal("250"))}

        await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

        # available ≈ 450 - 0(committed, self excluded) - fee; cap ≈ 224 ≥ 100
        assert bridge_db.get_deposit_by_id(deposit_id)["status"] == "minting"


class TestPendingNonceFloor:
    """#3314 — the sealed nonce ignores in-flight TRANSFERs; the floor
    takes the lowest unoccupied nonce ≥ sealed."""

    @pytest.mark.asyncio
    async def test_pending_occupant_bumps_nonce(self, tmp_path: Path, monkeypatch):
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({"transaction_hash": "0x1"}))
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        _ChainClient.account = {"nonce": 5, "balance": 10**30}
        sender = "0x" + "b" * 40
        _ChainClient.mempool_txs = [
            {"from": sender, "nonce": 5},
            {"from": "0x" + "e" * 40, "nonce": 5},  # other sender — ignored
            {"from": sender, "nonce": 7},
        ]

        class _Rec(_RecordingPostClient):
            outcome = _Resp({"transaction_hash": "0x" + "66" * 32})

        _Rec.posted = []
        monkeypatch.setattr(bm.httpx, "AsyncClient", _Rec)

        await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

        assert len(_Rec.posted) == 1
        # lowest gap ≥ 5 not in {5,7} → 6
        assert _Rec.posted[0]["nonce"] == 6

    @pytest.mark.asyncio
    async def test_empty_mempool_uses_sealed_nonce(self, tmp_path: Path, monkeypatch):
        bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({"transaction_hash": "0x1"}))
        monkeypatch.setattr(bm, "SharedHttpClient", _ChainClient)
        _ChainClient.account = {"nonce": 5, "balance": 10**30}
        _ChainClient.mempool_txs = []

        class _Rec(_RecordingPostClient):
            outcome = _Resp({"transaction_hash": "0x" + "77" * 32})

        _Rec.posted = []
        monkeypatch.setattr(bm.httpx, "AsyncClient", _Rec)

        await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

        assert _Rec.posted[0]["nonce"] == 5


@pytest.mark.asyncio
async def test_post_submit_failure_parks_failed_with_hash(tmp_path: Path, monkeypatch):
    """#3310: a failure after broadcast parks 'failed' AND keeps the
    submitted hash on the row for reconcile/adoption."""
    bm, bridge_db, deposit_id, recipient = _arm(monkeypatch, tmp_path, _Resp({"transaction_hash": "0x" + "cd" * 32}))

    # #3314: there is no post-submit 'completed' write for a boom to hit —
    # the first fallible write after broadcast is the 'verified'-scoped
    # tx-hash persist. Fail it once; the failure path re-persists onto
    # the 'failed' row.
    real_persist = bm._persist_mint_tx_hash
    calls = {"n": 0}

    def _boom_first_persist(dep_id, tx_hash, expected_statuses):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db gone")
        return real_persist(dep_id, tx_hash, expected_statuses)

    monkeypatch.setattr(bm, "_persist_mint_tx_hash", _boom_first_persist)

    await bm._mint_deposit(deposit_id, recipient, Decimal("100"))

    row = bridge_db.get_deposit_by_id(deposit_id)
    assert row["status"] == "failed"
    assert row["ait_tx_hash"] == "0x" + "cd" * 32
