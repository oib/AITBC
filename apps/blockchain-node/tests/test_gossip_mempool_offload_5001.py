"""#5001 pins — DRILL2-LOAD-STALL-1 (narrow hardening half).

The drill2 stall cascade's amplifier: gossip-driven mempool admission runs
synchronously on the event-loop thread (``main._gossip_tx_message`` →
``_validate_transaction_admission`` + ``mempool.add`` → sqlite COMMIT).
sqlite's busy-wait is a C-level sleep loop that never yields the thread, so
one gossiped tx arriving while the proposer's write transaction is open
freezes the *entire node* for a full busy-timeout — measured 30.0s freezes
in every drill2 leg, the freeze that then starves attestation collects,
tears down websocket keepalives and degrades rotation into the collapse.

The fix (the asymmetric-hardening direction from the investigation report,
matching the #1290/#1278 precedents for block import and the attestation
evidence save): the validate+add sequence runs in ``asyncio.to_thread`` so
the loop stays responsive through the contention — admission itself still
serializes behind the write lock, as it must, but the node keeps proposing,
attesting and answering keepalives while it waits.

These pins measure the property that matters — loop responsiveness during a
contended admission — with a real file-backed sqlite mempool behind a real
externally-held write lock, not a mock: pre-fix the concurrent ticker
starves for the whole contention window; post-fix it keeps beating and the
admission completes correctly once the lock releases.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from types import SimpleNamespace

import pytest
from eth_keys import keys

from aitbc_chain.base_models import Account
from aitbc_chain.mempool import DatabaseMempool
from aitbc_chain.rpc.utils import sign_transaction_data

CHAIN = "test-chain"
SENDER_KEY = keys.PrivateKey(b"\x33" * 32)
SENDER = SENDER_KEY.public_key.to_checksum_address()

TICK = 0.05
WINDOW = 1.0


def _signed_transfer(nonce: int = 0, chain_id: str = CHAIN) -> dict:
    tx: dict = {
        "from": SENDER,
        "to": "0x0000000000000000000000000000000000000eef",
        "amount": 100,
        "fee": 1,
        "nonce": nonce,
        "type": "TRANSFER",
        "payload": {},
        "chain_id": chain_id,
    }
    tx["signature"] = sign_transaction_data(tx, "0x" + "33" * 32)
    return tx


@pytest.fixture
def wired(session, monkeypatch, tmp_path):
    """A real file-backed DatabaseMempool plus admission validation wired to
    the prod-parity scratch session (sender seeded, balance ample).

    Validation only reads chain state — in WAL those reads never stall
    behind the writer — so the contention honestly needs to live on the
    mempool database alone, which is exactly where production puts it
    (``MEMPOOL_DB_URL`` points inside chain.db on the drill nodes)."""
    mp = DatabaseMempool(f"sqlite:///{tmp_path}/mp.db", min_fee=0)
    session.add(Account(chain_id=CHAIN, address=SENDER, balance=10_000_000, nonce=0))
    session.commit()
    monkeypatch.setattr(
        "aitbc_chain.rpc.transactions.session_scope",
        lambda *a, **k: contextlib.nullcontext(session),
    )
    yield mp, session
    # DatabaseMempool engines pool connections; dispose so the tmp file is
    # released even if a test fails mid-contention.
    mp._engine.dispose()


def _hold_write_lock(db_path) -> sqlite3.Connection:
    """Hold the sqlite write lock on ``db_path`` exactly the way the
    proposer's open write transaction does — a bare BEGIN IMMEDIATE on a
    second connection."""
    conn = sqlite3.connect(str(db_path), timeout=1, isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    return conn


def _gossip_call():
    from aitbc_chain.main import BlockchainNode

    # ``_gossip_tx_message`` never touches ``self`` — invoke it unbound with a
    # dummy so the pin exercises the real production body, not a copy.
    return BlockchainNode._gossip_tx_message


def test_contended_admission_keeps_the_loop_responsive(wired, tmp_path):
    """The decisive defect pin: with the write lock held, admission must not
    freeze the loop. Pre-fix the validate+add busy-waits inline — the ticker
    gets zero beats for the whole window (the drill2 30s freeze compressed
    into one second); post-fix admission waits in its thread and the ticker
    beats through the entire contention. The lock is released inside the
    loop lifetime and the admission completes cleanly — also proving the
    wait was serialization, not loss."""
    mp, _session = wired
    lock = _hold_write_lock(tmp_path / "mp.db")
    beats: list[float] = []
    tx_sub = SimpleNamespace(topic="transactions")
    fn = _gossip_call()

    async def scenario() -> None:
        stop = asyncio.Event()

        async def ticker() -> None:
            while not stop.is_set():
                beats.append(time.monotonic())
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.sleep(TICK)

        tick_task = asyncio.create_task(ticker())
        admission = asyncio.create_task(fn(None, tx_sub, _signed_transfer(), mp))
        await asyncio.sleep(WINDOW)  # the contention window — admission is busy-waiting throughout
        stop.set()
        tick_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await tick_task
        lock.execute("ROLLBACK")
        lock.close()
        await asyncio.wait_for(admission, timeout=10)

    asyncio.run(scenario())
    gaps = [b2 - b1 for b1, b2 in zip(beats, beats[1:], strict=False)]
    worst = max(gaps) if gaps else float("inf")
    assert len(beats) >= WINDOW / TICK * 0.5, (
        f"loop starved during contended admission: {len(beats)} beats in {WINDOW}s "
        f"(worst gap {worst:.2f}s) — the drill2 freeze shape"
    )
    assert worst < WINDOW / 2, f"loop froze for {worst:.2f}s contiguous inside the window"
    rows = mp.list_transactions(CHAIN)
    assert len(rows) == 1, "the contended admission must complete once the lock releases — delayed, never lost"


def test_admission_completes_once_the_lock_releases(wired, tmp_path):
    """Contention delayed, not lost: after the write lock releases, a
    contended admission completes and the tx is in the pool — the offload
    changes *where* the wait happens, never *whether* admission works."""
    mp, _session = wired
    lock = _hold_write_lock(tmp_path / "mp.db")
    tx_sub = SimpleNamespace(topic="transactions")
    fn = _gossip_call()

    async def scenario() -> None:
        admission = asyncio.create_task(fn(None, tx_sub, _signed_transfer(), mp))
        await asyncio.sleep(0.4)  # admission is now waiting behind the lock
        lock.execute("ROLLBACK")
        lock.close()
        await asyncio.wait_for(admission, timeout=10)

    asyncio.run(scenario())
    rows = mp.list_transactions(CHAIN)
    assert any(getattr(r, "tx_hash", None) for r in rows), "the delayed admission never landed"


def test_uncontended_admission_lands(wired):
    """The plain path unchanged: a valid signed gossip tx is admitted."""
    mp, _session = wired
    tx_sub = SimpleNamespace(topic="transactions")
    fn = _gossip_call()
    asyncio.run(fn(None, tx_sub, _signed_transfer(), mp))
    rows = mp.list_transactions(CHAIN)
    assert len(rows) == 1


def test_rejected_admission_still_dropped(wired):
    """Validation failures still drop on the admission path — the offload
    must not change classification (an unsigned tx never reaches the pool)."""
    mp, _session = wired
    tx = _signed_transfer()
    del tx["signature"]
    tx_sub = SimpleNamespace(topic="transactions")
    fn = _gossip_call()
    asyncio.run(fn(None, tx_sub, tx, mp))
    rows = mp.list_transactions(CHAIN)
    assert len(rows) == 0


def test_unknown_sender_still_dropped(wired, session):
    """The account gate still fires through the offload: a signed tx naming
    a sender with no chain account is refused."""
    mp, _session = wired
    foreign_key = keys.PrivateKey(b"\x44" * 32)
    foreign = foreign_key.public_key.to_checksum_address()
    tx = _signed_transfer()
    tx["from"] = foreign
    tx["signature"] = sign_transaction_data(tx, "0x" + "44" * 32)
    tx_sub = SimpleNamespace(topic="transactions")
    fn = _gossip_call()
    asyncio.run(fn(None, tx_sub, tx, mp))
    rows = mp.list_transactions(CHAIN)
    assert len(rows) == 0


def test_p2p_relay_admission_keeps_the_loop_responsive(wired, tmp_path, monkeypatch):
    """The dormant-TCP-mesh sibling of the decisive pin: ``p2p_network``'s
    relay path ran the identical inline validate+add sequence and would
    freeze the loop the same way the moment the transport is enabled. The
    offload must cover it too."""
    mp, _session = wired
    monkeypatch.setattr("aitbc_chain.mempool._MEMPOOL", mp, raising=False)
    # ``get_mempool`` inside the relay resolves the module singleton; point it
    # at the contended pool. (The gossip pin passes the pool explicitly; the
    # relay path reads the singleton itself.)
    monkeypatch.setattr("aitbc_chain.p2p_network.get_mempool", lambda: mp, raising=False)
    import aitbc_chain.p2p_network as p2p_mod

    net = p2p_mod.P2PNetworkService("127.0.0.1", 0, "pin-node", chain_id=CHAIN)
    lock = _hold_write_lock(tmp_path / "mp.db")
    beats: list[float] = []

    async def scenario() -> None:
        stop = asyncio.Event()

        async def ticker() -> None:
            while not stop.is_set():
                beats.append(time.monotonic())
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.sleep(TICK)

        tick_task = asyncio.create_task(ticker())
        admission = asyncio.create_task(net._relay_p2p_transaction(_signed_transfer(), writer=None, peer_id="pin-peer"))
        await asyncio.sleep(WINDOW)
        stop.set()
        tick_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await tick_task
        lock.execute("ROLLBACK")
        lock.close()
        await asyncio.wait_for(admission, timeout=10)

    asyncio.run(scenario())
    gaps = [b2 - b1 for b1, b2 in zip(beats, beats[1:], strict=False)]
    worst = max(gaps) if gaps else float("inf")
    assert len(beats) >= WINDOW / TICK * 0.5, (
        f"p2p relay admission starved the loop: {len(beats)} beats in {WINDOW}s (worst gap {worst:.2f}s)"
    )
    assert worst < WINDOW / 2
    assert len(mp.list_transactions(CHAIN)) == 1
