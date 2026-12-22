"""#5019 regression pins — the shared escrow-transfer scan cursor must never
drop an unresolved lock. Pre-fix the scan's high-water mark advanced when rows
were FETCHED, not when they were handled, and only the newest 2,000 rows below
it were re-read: a lock left for retry (endpoint refusal, seal depth, handler
exception) — or never even seen by its owning lane because another lane's poll
moved the shared cursor first — vanished permanently once 2,000 newer
escrow transfers existed. Post-fix every sealed inflow is recorded in the
durable ``escrow_scan_inbox`` before the cursor moves, and both lanes consume
and retry from that table.

Pin matrix:
  P1  auditor case 1a — order_funded refused (503), 2,000 newer transfers,
      endpoint recovers: the lock must still be funded (pre-fix: never)
  P2  auditor case 1b — same loss through the seal-depth deferral
  P3  auditor case 2 — the exchange lane's poll moves the shared cursor past
      a sell lock the sell lane has never seen: the sell lane must still
      record it (pre-fix: nothing, ever)
  P4  control — 1,000 newer transfers (inside the re-check window): funded
      pre-fix AND post-fix
  P5  handler exception at first sight — retried from the inbox, funded once
      the exception clears
  P6  consumed rows leave the pending set — terminal handling does not
      re-execute side effects poll after poll
  P7  unsealed / apply-failed inflows are never inboxed — no value moved,
      nothing to retry (the re-check window covers seal upgrades as before)
"""

import asyncio
import sqlite3

import pytest
from apps.wallet.tests import test_exchange_settlement_monitor as T
from apps.wallet.tests.test_exchange_settlement_monitor import exchange_env as _imported_exchange_env
from wallet_app.bridge import bridge_db
from wallet_app.bridge import exchange_settlement_monitor as esm
from wallet_app.bridge import sell_escrow_monitor as sellmon

exchange_env = _imported_exchange_env


def run(c):
    return asyncio.run(c)


def _add(env, tx):
    tx["recipient"] = env["escrow"]
    env["transfers"].append(tx)
    return tx


def _flood(env, n):
    for _ in range(n):
        i = len(env["transfers"]) + 1
        _add(
            env,
            {
                "tx_hash": "0x" + f"{i:064x}"[-64:],
                "sender": T.SELLER_AIT,
                "value": 1,
                "status": "confirmed",
                "block_height": 10,
                "payload": {"sell_float": True},
            },
        )


def _order(env):
    return T._insert_order(
        env,
        amount="100",
        remaining="100",
        amount_ticks=10**10,
        remaining_ticks=10**10,
        seller_eth_address=T.SELLER_ETH,
    )


def _xpoll(env):
    cfg = esm._exchange_config()
    run(esm._scan_order_locks(cfg, env["chain_height"]))


def _funded(env):
    return [p for p in env["posts"] if p.get("event") == "order_funded"]


def _inbox_rows():
    conn = sqlite3.connect(bridge_db.DB_PATH)
    try:
        return conn.execute("SELECT tx_hash, sell_done, exchange_done FROM escrow_scan_inbox").fetchall()
    finally:
        conn.close()


LOCK = "0x" + "ab" * 32


@pytest.mark.parametrize("why", ["http503", "depth"])
def test_p1_p2_refused_or_shallow_lock_survives_window_exit(exchange_env, why):
    """P1/P2 — the auditor's case 1: a lock left unmarked for retry must be
    retried from the durable inbox even after 2,000 newer transfers push it
    out of the re-check window. Pre-fix it was never funded."""
    env = exchange_env
    oid = _order(env)
    tx = T._lock_tx(oid, LOCK, T.SELLER_AIT, 100 * 36_000_000)
    if why == "depth":
        tx["block_height"] = env["chain_height"]  # sealed but not deep enough yet
    else:
        env["post_responses"]["order_funded"] = (503, {})
    _add(env, tx)
    _xpoll(env)
    assert bridge_db.monitor_mark(f"lock:{LOCK}") is None  # left for retry, as designed

    _flood(env, 2000)
    _xpoll(env)
    assert bridge_db.monitor_mark(f"lock:{LOCK}") is None  # still refused/shallow

    env["post_responses"].clear()
    env["chain_height"] += 50  # deep enough now
    before = len(_funded(env))
    for _ in range(3):
        _xpoll(env)
    assert len(_funded(env)) - before == 1, "the lock must be funded once the refusal clears"
    mark = bridge_db.monitor_mark(f"lock:{LOCK}")
    assert mark is not None and mark["outcome"] == "funded"


def test_p4_control_inside_recheck_window(exchange_env):
    """P4 control — 1,000 newer transfers stay inside the re-check window:
    funded pre-fix AND post-fix (mutation-invariant control)."""
    env = exchange_env
    oid = _order(env)
    tx = T._lock_tx(oid, LOCK, T.SELLER_AIT, 100 * 36_000_000)
    env["post_responses"]["order_funded"] = (503, {})
    _add(env, tx)
    _xpoll(env)
    _flood(env, 1000)
    _xpoll(env)
    env["post_responses"].clear()
    before = len(_funded(env))
    for _ in range(3):
        _xpoll(env)
    assert len(_funded(env)) - before == 1


def test_p3_sell_lock_survives_other_lane_moving_marker(exchange_env):
    """P3 — the auditor's case 2: the exchange lane polls first and moves the
    shared cursor past a sell lock the sell lane has never seen. Post-fix the
    lock waits in the inbox; pre-fix the sell lane never recorded it."""
    env = exchange_env
    _flood(env, 5)
    run(sellmon._fetch_transfers_scan(env["escrow"]))  # establish the cursor baseline

    h = "0x" + "99" * 32
    _add(
        env,
        {
            "tx_hash": h,
            "sender": T.SELLER_AIT,
            "value": 5 * 36_000_000,
            "status": "confirmed",
            "block_height": 10,
            "payload": {},
        },
    )
    _flood(env, 2000)
    _xpoll(env)  # the OTHER lane moves the shared cursor past the lock
    for _ in range(3):
        run(sellmon._scan_escrow_locks(sellmon._sell_config()))
    row = bridge_db.get_sell_lock_by_ait_tx_hash(h)
    assert row is not None, "the sell lane must record the lock from the durable inbox"


def test_p5_handler_exception_retries_from_inbox(exchange_env, monkeypatch):
    """P5 — a handler exception at first sight must not lose the lock: the
    inbox row stays pending and the retry succeeds once the failure clears,
    even with the row long outside the re-check window."""
    env = exchange_env
    oid = _order(env)
    tx = T._lock_tx(oid, LOCK, T.SELLER_AIT, 100 * 36_000_000)
    _add(env, tx)

    real_outcome = esm._order_lock_outcome
    failing = {"on": True}

    async def _flaky(*args, **kwargs):
        if failing["on"]:
            raise ConnectionError("synthetic transient failure")
        return await real_outcome(*args, **kwargs)

    monkeypatch.setattr(esm, "_order_lock_outcome", _flaky)
    _xpoll(env)
    assert bridge_db.monitor_mark(f"lock:{LOCK}") is None
    assert len(_funded(env)) == 0

    _flood(env, 2000)
    _xpoll(env)  # still failing — THIS poll moves the shared cursor past the lock
    assert bridge_db.monitor_mark(f"lock:{LOCK}") is None
    failing["on"] = False  # the handler recovers; only the inbox can save the lock now
    for _ in range(3):
        _xpoll(env)
    assert len(_funded(env)) == 1, "the exception-deferred lock must still be funded"
    mark = bridge_db.monitor_mark(f"lock:{LOCK}")
    assert mark is not None and mark["outcome"] == "funded"


def test_p6_consumed_rows_leave_pending_set(exchange_env):
    """P6 — terminal handling marks the inbox row done: the pending set drains
    and side effects do not re-execute across polls."""
    env = exchange_env
    oid = _order(env)
    tx = T._lock_tx(oid, LOCK, T.SELLER_AIT, 100 * 36_000_000)
    _add(env, tx)
    _xpoll(env)
    assert len(_funded(env)) == 1
    for row in _inbox_rows():
        if row[0] == LOCK:
            assert row[2] == 1, "exchange_done must be set after terminal handling"
    pending = bridge_db.get_escrow_inbox_pending("exchange")
    assert all((t.get("tx_hash") or t.get("hash")) != LOCK for t in pending)
    for _ in range(3):
        _xpoll(env)
    assert len(_funded(env)) == 1, "order_funded must not re-post for a consumed row"


def test_p7_unsealed_inflows_never_inboxed(exchange_env):
    """P7 — a tx without a sealed confirmed leg has moved no value: it must
    never enter the inbox. Seal upgrades keep riding the re-check window."""
    env = exchange_env
    _add(
        env,
        {
            "tx_hash": "0x" + "77" * 32,
            "sender": T.SELLER_AIT,
            "value": 5 * 36_000_000,
            "status": "pending",
            "block_height": None,
            "payload": {},
        },
    )
    _add(
        env,
        {
            "tx_hash": "0x" + "88" * 32,
            "sender": T.SELLER_AIT,
            "value": 5 * 36_000_000,
            "status": "failed",
            "block_height": 10,
            "payload": {},
        },
    )
    run(sellmon._fetch_transfers_scan(env["escrow"]))
    hashes = {row[0] for row in _inbox_rows()}
    assert "0x" + "77" * 32 not in hashes
    assert "0x" + "88" * 32 not in hashes


def test_p8_inbox_write_failure_halts_before_cursor_write(exchange_env, monkeypatch):
    """P8 — fail closed: when the inbox write itself fails, the scan must
    raise BEFORE the cursor state is written. Swallowing the failure would
    advance the cursor past rows nobody recorded — the exact defect the
    inbox exists to close. The next poll re-covers the same window."""
    env = exchange_env
    _add(
        env,
        {
            "tx_hash": "0x" + "55" * 32,
            "sender": T.SELLER_AIT,
            "value": 5 * 36_000_000,
            "status": "confirmed",
            "block_height": 10,
            "payload": {},
        },
    )

    state = {"broken": True}
    real_upsert = sellmon.upsert_escrow_scan_inbox

    def _sometimes_broken(entries):
        if state["broken"]:
            raise sqlite3.OperationalError("database is locked")
        return real_upsert(entries)

    monkeypatch.setattr(sellmon, "upsert_escrow_scan_inbox", _sometimes_broken)
    with pytest.raises(sqlite3.OperationalError):
        run(sellmon._fetch_transfers_scan(env["escrow"]))
    assert sellmon._escrow_scan_high_water() is None, "the cursor must not move when the inbox write fails"
    state["broken"] = False
    rows = run(sellmon._fetch_transfers_scan(env["escrow"]))
    assert rows, "the re-covered window returns the rows"
    assert sellmon._escrow_scan_high_water() is not None
    hashes = {row[0] for row in _inbox_rows()}
    assert "0x" + "55" * 32 in hashes, "the row is inboxed once the write recovers"
