"""AUDIT-BN-UNENCODABLE-SCAN-RECURSION-1 (#5274) — a deeply nested payload must
never end a block-build turn, and must never enter the pool unscanned.

The audit's mechanics, verified on node2: the #5248 text scan recursed with
no depth limit; a transaction nested ~1000 deep (about 2 KB, far under the
128 KiB size cap) blew Python's recursion limit inside the builder's
partition — before the proposal try-block — and every proposer holding the
entry failed each turn for an hour at zero cost. The market GPU_REGISTER
branch never scanned at all, which is how the payload reached the pool.

Three layers, mirroring the done-when exactly:

1. **The scan is bounded** — iterative, with content nested past
   MAX_SCAN_DEPTH treated as undecodable, never raised as RecursionError.
2. **Self-cost isolation** — an entry that cannot be scanned costs only
   itself its place at build time, in BOTH mempool modes; a scan failure
   isolates the entry instead of killing the turn.
3. **GPU_REGISTER is scanned at intake** like every other admission path.

Pin classes:
  defect  — bounded scan, intake refusal on both routes, builder isolation;
            fail pre-fix
  control — surrogate detection unchanged, legitimate deep-enough content
            admitted and built; pass before and after
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlmodel import Session, create_engine

from aitbc_chain.config import ProposerConfig
from aitbc_chain.consensus.poa import PoAProposer
from aitbc_chain.mempool import DatabaseMempool

CHAIN = "scanrec-5274"
SURROGATE = "\ud800"

_HONEST = {
    "from": "0x" + "aa" * 20,
    "to": "0x" + "bb" * 20,
    "amount": 1,
    "value": 1,
    "fee": 1,
    "nonce": 1,
    "type": "TRANSFER",
    "payload": {},
    "chain_id": CHAIN,
    "signature": "0xsig",
}


def _tx_body(**overrides) -> dict[str, Any]:
    body = dict(_HONEST)
    body.update(overrides)
    return body


def _nest(depth: int) -> dict[str, Any]:
    # depth nested dicts around a leaf: nest(1) == {"a": "leaf"}
    inner: Any = "leaf"
    for _ in range(depth):
        inner = {"a": inner}
    return inner


def _scan(value):
    # Lazy import — the primitive is post-fix machinery; the file must still
    # collect against a pre-fix tree so the split measures honestly.
    from aitbc_chain.mempool import unencodable_text_path

    return unencodable_text_path(value)


class TestScanBounded:
    """Done-when 1: the scan is bounded and iterative."""

    def test_p1_over_deep_content_is_reported_not_recursed(self):
        # The audit verbatim: ~1000-deep nesting passes the recursion limit
        # of the recursive scan. Post-fix the scan iterates, so a payload far
        # past any recursion budget is simply reported — no exception.
        try:
            found = _scan({"payload": _nest(1000)})
        except RecursionError:
            pytest.fail("the scan raised RecursionError — the audit's exact kill mechanism")
        assert found is not None, "over-deep content must report as undecodable"

    def test_p2_depth_one_past_the_bound_is_reported(self):
        # The boundary, exactly: a chain whose deepest container sits one
        # level past MAX_SCAN_DEPTH reports at that container.
        try:
            from aitbc_chain.mempool_common import MAX_SCAN_DEPTH
        except ImportError:
            MAX_SCAN_DEPTH = 64  # pre-fix tree: see c1 — the failure must be the scan verdict, not the missing constant

        over = _nest(MAX_SCAN_DEPTH + 2)  # deepest container at depth MAX+1 below this root
        assert _scan(over) is not None

    def test_scan_failure_inside_the_class_never_raises(self):
        # A pathological mixture — recursion-killing depth AND a surrogate
        # hidden deeper still — returns the depth report instead of raising.
        # Pre-fix the recursive scan dies in the nesting before it ever
        # reaches the surrogate: the audit's mechanism verbatim.
        deep = _nest(1200)
        node = deep
        while isinstance(node.get("a"), dict):
            node = node["a"]
        node["a"] = SURROGATE
        try:
            found = _scan(deep)
        except RecursionError:
            pytest.fail("the scan raised RecursionError — the audit's exact kill mechanism")
        assert found is not None

    def test_c1_exactly_at_the_bound_still_scans_clean(self):
        # Control: content nested exactly to the bound is legitimate — the
        # scan descends into a container at exactly MAX_SCAN_DEPTH and finds
        # nothing. Pre-fix recursion also passes this; the pin fixes the
        # boundary semantics against drift in either direction.
        try:
            from aitbc_chain.mempool_common import MAX_SCAN_DEPTH
        except ImportError:
            MAX_SCAN_DEPTH = 64  # pre-fix tree: the constant is post-fix machinery — the value is the pin's premise

        at_bound = _nest(MAX_SCAN_DEPTH)  # deepest container at depth MAX-1 below this root
        assert _scan(at_bound) is None

    def test_c2_surrogate_detection_unchanged(self):
        # Control: the #5248 verdicts survive byte-exactly — flat field,
        # nested path, key scan.
        assert _scan(_tx_body(to=SURROGATE)) == "to"
        found = _scan(_tx_body(payload={"note": {"deep": [SURROGATE]}}))
        assert found is not None and found.startswith("payload")
        assert _scan(_tx_body(payload={"note": "ok-🙂"})) is None

    def test_c3_legitimate_deep_content_scans_clean(self):
        # Control: 30-level nesting — far past anything a real payload
        # carries — is comfortably inside the bound.
        assert _scan({"payload": {"nested": _nest(30)}}) is None


class TestIntakeRefusal:
    """Done-when 1 at the doors: over-deep content is refused, never raised,
    on the plain-submit funnel; done-when 3 covers the market branch below."""

    def test_p3_plain_submit_refuses_over_deep_without_recursion(self):
        from aitbc_chain.rpc.transactions import _validate_transaction_admission

        body = _tx_body(payload={"nested": _nest(100)})
        try:
            _validate_transaction_admission(body, None)
        except ValueError as exc:
            assert "UTF-8 encodable" in str(exc)
            return
        except RecursionError:
            pytest.fail("intake raised RecursionError instead of refusing")
        pytest.fail("over-deep content was not refused at intake")


GPU_KEY = "0x" + "33" * 32


def _register_tx(payload_extra: dict[str, Any]) -> dict[str, Any]:
    from aitbc.crypto.crypto import derive_ethereum_address
    from aitbc.utils import DEFAULT_TX_FEE_UNITS
    from aitbc_chain.rpc.utils import sign_transaction_data

    sender = derive_ethereum_address(GPU_KEY)
    tx: dict[str, Any] = {
        "from": sender,
        "to": sender,
        "amount": 0,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": 0,
        "type": "GPU_REGISTER",
        "chain_id": CHAIN,
        "payload": {"gpu_id": "gpu-5274", "miner_id": "miner-1", "model": "RTX 4090", **payload_extra},
    }
    tx["signature"] = sign_transaction_data(tx, GPU_KEY)
    return tx


@pytest.mark.asyncio
class TestMarketRouteScan:
    """Done-when 3: the GPU_REGISTER branch is scanned at intake like every
    other admission path — the audit's payload entered exactly here."""

    async def _submit(self, tx: dict[str, Any], mempool: Any) -> Any:
        from aitbc_chain.rpc import transactions as tx_mod

        with patch("aitbc_chain.mempool.get_mempool", return_value=mempool), patch.object(tx_mod, "_queue_peer_fanout"):
            try:
                return tx_mod.submit_market_transaction(MagicMock(), tx)
            except HTTPException as exc:
                return exc

    @pytest.fixture
    def supported(self, monkeypatch):
        monkeypatch.setattr("aitbc_chain.rpc.utils.get_supported_chains", lambda: [CHAIN])

    def _mock_pool(self) -> MagicMock:
        pool = MagicMock()
        pool.add = MagicMock(return_value="0xtxhash")
        return pool

    async def test_p4_market_gpu_register_refuses_over_deep(self, supported):
        # The audit's entry path verbatim: a signed GPU_REGISTER carrying a
        # 100-deep payload. Pre-fix the branch never scanned — mempool.add
        # was reached. Post-fix the refusal fires before any other verdict.
        pool = self._mock_pool()
        result = await self._submit(_register_tx({"nested": _nest(100)}), pool)
        assert isinstance(result, HTTPException) and result.status_code == 400
        assert "UTF-8 encodable" in result.detail
        pool.add.assert_not_called()

    async def test_p5_market_gpu_register_refuses_surrogate(self, supported):
        # The branch never scanned for the original #5248 class either — a
        # surrogate payload field entered the pool unscanned here.
        pool = self._mock_pool()
        result = await self._submit(_register_tx({"note": SURROGATE}), pool)
        assert isinstance(result, HTTPException) and result.status_code == 400
        assert "UTF-8 encodable" in result.detail
        pool.add.assert_not_called()

    async def test_c4_market_gpu_register_honest_still_admitted(self, supported):
        # Control: the honest registration shape is unaffected.
        pool = self._mock_pool()
        result = await self._submit(_register_tx({}), pool)
        assert isinstance(result, dict) and result["success"] is True
        pool.add.assert_called_once()

    async def test_c5_market_gpu_register_deep_within_bound_admitted(self, supported):
        # Control: 30-level nesting in a registration is exotic but
        # legitimate — inside the bound it must still be admitted.
        pool = self._mock_pool()
        result = await self._submit(_register_tx({"nested": _nest(30)}), pool)
        assert isinstance(result, dict) and result["success"] is True
        pool.add.assert_called_once()


def _make_proposer(db_url: str) -> PoAProposer:
    from aitbc_chain.metadata import chain_metadata

    config = ProposerConfig(
        chain_id=CHAIN,
        proposer_id="test-node",
        interval_seconds=1,
        max_block_size_bytes=1_000_000,
        max_txs_per_block=100,
    )
    engine = create_engine(db_url)
    chain_metadata.create_all(engine)
    proposer = PoAProposer(config=config, session_factory=lambda: Session(engine))
    proposer._logger = MagicMock()
    return proposer


def _seed_pool(db_url: str, entries: list[tuple[str, dict[str, Any]]]) -> DatabaseMempool:
    # Direct-insert entries, bypassing admission — the only way poison can
    # exist in a pool post-fix (a pre-fix pool, a rogue writer, or a row that
    # raced the refusal in). The builder-side defense exists for exactly
    # those paths.
    from aitbc_chain.mempool_common import MempoolEntry

    pool = DatabaseMempool(db_url)
    engine = pool._engine  # noqa: SLF001
    with Session(engine) as session:
        for tx_hash, content in entries:
            stored = json.dumps(content, sort_keys=True, separators=(",", ":"))
            session.add(
                MempoolEntry(
                    chain_id=CHAIN,
                    tx_hash=tx_hash,
                    content=stored,
                    fee=1,
                    size_bytes=len(stored.encode()),
                    received_at=1.0,
                    sender=str(content.get("from") or "").lower() or None,
                    nonce=content.get("nonce"),
                    signed=True,
                )
            )
        session.commit()
    return pool


def _collect(proposer, mempool, *, reservation: bool):
    out: set[str] = set()
    kwargs: dict[str, Any] = {"mempool_hashes_out": out}
    if reservation:
        kwargs.update(
            reservation_owner="test-owner",
            reservation_proposer="0x" + "0" * 40,
            reservation_height=2,
            reservation_round=0,
        )
    result = proposer._collect_proposal_txs(  # noqa: SLF001
        proposer._session_factory(),
        mempool,
        block_version=2,
        **kwargs,
    )
    pending = result[0]
    undecodable = list(result[5]) if len(result) > 5 else []
    return pending, undecodable


class TestBuilderIsolation:
    """Done-when 2: an entry that cannot be scanned costs only itself its
    place, never the turn — in both mempool modes."""

    def test_p6_reservation_mode_over_deep_entry_isolated(self, tmp_path):
        db_url = f"sqlite:///{tmp_path}/pool-res.db"
        honest1 = _tx_body(nonce=1)
        honest2 = _tx_body(nonce=2)
        poison = _tx_body(nonce=3, payload={"nested": _nest(100)})
        pool = _seed_pool(
            db_url,
            [("0x" + "11" * 32, honest1), ("0x" + "22" * 32, poison), ("0x" + "33" * 32, honest2)],
        )
        proposer = _make_proposer(db_url)
        try:
            pending, undecodable = _collect(proposer, pool, reservation=True)
        except RecursionError:
            pytest.fail("the turn died of RecursionError — the audit's exact stall")
        assert [tx.tx_hash for tx in undecodable] == ["0x" + "22" * 32], "the poison costs itself its place"
        assert sorted(tx.tx_hash for tx in pending) == ["0x" + "11" * 32, "0x" + "33" * 32], (
            "the honest entries proceed — the turn survives"
        )

    def test_p7_drain_mode_over_deep_entry_isolated(self, tmp_path):
        db_url = f"sqlite:///{tmp_path}/pool-drain.db"
        honest = _tx_body(nonce=1)
        poison = _tx_body(nonce=2, payload={"nested": _nest(100)})
        pool = _seed_pool(db_url, [("0x" + "11" * 32, honest), ("0x" + "22" * 32, poison)])
        proposer = _make_proposer(db_url)
        try:
            pending, undecodable = _collect(proposer, pool, reservation=False)
        except RecursionError:
            pytest.fail("the turn died of RecursionError — the audit's exact stall")
        assert [tx.tx_hash for tx in undecodable] == ["0x" + "22" * 32]
        assert [tx.tx_hash for tx in pending] == ["0x" + "11" * 32]

    def test_p8_scan_failure_isolates_only_the_entry(self, tmp_path):
        # The done-when-2 literal: an entry that CANNOT be scanned — here a
        # scan that still raises, simulating any future scan defect — costs
        # only itself. The honest entry must proceed regardless.
        db_url = f"sqlite:///{tmp_path}/pool-scanfail.db"
        honest = _tx_body(nonce=1)
        poison = _tx_body(nonce=2)
        pool = _seed_pool(db_url, [("0x" + "11" * 32, honest), ("0x" + "22" * 32, poison)])
        proposer = _make_proposer(db_url)

        real_scan = __import__("aitbc_chain.mempool", fromlist=["unencodable_text_path"]).unencodable_text_path

        def flaky_scan(content):
            if content.get("nonce") == 2:
                raise RecursionError("simulated scan failure")
            return real_scan(content)

        with patch("aitbc_chain.mempool.unencodable_text_path", side_effect=flaky_scan):
            # the gates module imports the scan at call time inside the method;
            # patching the mempool attribute covers both call sites
            try:
                pending, undecodable = _collect(proposer, pool, reservation=False)
            except RecursionError:
                pytest.fail("one entry's scan failure killed the whole turn")
        assert [tx.tx_hash for tx in undecodable] == ["0x" + "22" * 32], "the unscannable entry costs only itself"
        assert [tx.tx_hash for tx in pending] == ["0x" + "11" * 32], "the honest entry proceeds"

    def test_p9_scan_failure_isolates_a_pre_registered_row_the_same(self, tmp_path):
        # The hydration twin: pre-registered rows (bridge releases and
        # legacy internal issuance) are scanned through the same isolation
        # wrapper — an unscannable row must cost only itself, never the
        # turn. Seeded as a confirmed, block_height=None Transaction row,
        # which is exactly what the hydration drain re-collects.
        from aitbc_chain.base_models import Transaction

        db_url = f"sqlite:///{tmp_path}/pool-prereg.db"
        honest = _tx_body(nonce=1)
        pool = _seed_pool(db_url, [("0x" + "11" * 32, honest)])
        proposer = _make_proposer(db_url)
        engine = pool._engine  # noqa: SLF001
        probe_hash = "0x" + "77" * 32
        with Session(engine) as session:
            session.add(
                Transaction(
                    chain_id=CHAIN,
                    tx_hash=probe_hash,
                    block_height=None,
                    sender="bridge_release",
                    recipient="0x" + "bb" * 20,
                    payload={"probe": "scan-me"},
                    envelope=None,
                    value=1,
                    fee=0,
                    nonce=0,
                    timestamp=None,
                    status="confirmed",
                    type="BRIDGE_RELEASE_PROBE",
                    tx_metadata=None,
                )
            )
            session.commit()

        real_scan = __import__("aitbc_chain.mempool", fromlist=["unencodable_text_path"]).unencodable_text_path

        def flaky_scan(content):
            if content.get("type") == "BRIDGE_RELEASE_PROBE":
                raise RecursionError("simulated scan failure")
            return real_scan(content)

        with patch("aitbc_chain.mempool.unencodable_text_path", side_effect=flaky_scan):
            try:
                pending, undecodable = _collect(proposer, pool, reservation=False)
            except RecursionError:
                pytest.fail("one pre-registered row's scan failure killed the whole turn")
        assert probe_hash in [tx.tx_hash for tx in undecodable], "the unscannable row costs only itself"
        assert "0x" + "11" * 32 in [tx.tx_hash for tx in pending], "the honest pool entry proceeds"

    def test_c6_deep_within_bound_entry_is_built_not_isolated(self, tmp_path):
        # Control: a legitimate deep-but-in-bounds payload is neither refused
        # nor isolated — it proceeds to the block.
        db_url = f"sqlite:///{tmp_path}/pool-deepok.db"
        honest = _tx_body(nonce=1, payload={"nested": _nest(30)})
        pool = _seed_pool(db_url, [("0x" + "11" * 32, honest)])
        proposer = _make_proposer(db_url)
        pending, undecodable = _collect(proposer, pool, reservation=False)
        assert [tx.tx_hash for tx in pending] == ["0x" + "11" * 32]
        assert undecodable == []

    def test_c7_clean_pool_unaffected(self, tmp_path):
        # Control: the honest path carries zero isolation noise.
        db_url = f"sqlite:///{tmp_path}/pool-clean.db"
        honest = _tx_body(nonce=1)
        pool = _seed_pool(db_url, [("0x" + "11" * 32, honest)])
        proposer = _make_proposer(db_url)
        pending, undecodable = _collect(proposer, pool, reservation=False)
        assert [tx.tx_hash for tx in pending] == ["0x" + "11" * 32]
        assert undecodable == []
