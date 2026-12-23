"""#5149 pins — the escrow scan inbox must never starve newer locks.

Pre-fix both lanes consumed only the 500 oldest undone inbox rows and a
row whose handling raised was never marked done — retried forever. The
sender chooses the content: ``"²"`` passes ``str.isdigit()`` but raises in
``int()``, and a 30-digit number parses but overflows sqlite's int64
rowid — 500 small transfers filled the window permanently and no newer
sell lock or order funding was ever read. Post-fix:

- sender content can never raise in the order-id parser (unicode digits,
  unbounded integers) — such rows classify terminally in one pass
- the consumption window stays oldest-first over the rows DUE for
  retry — insertion order is the fairness contract, neither fresh rows
  nor retries can crowd the other out — while persistence backs off
  quadratically to an hour after a three-attempt fast-retry budget
  (genuine transients retry at poll cadence): poison rows leave the due
  set instead of occupying window slots forever, and are never dropped
- a backlog alert fires when undone rows pile up, with the age computed
  in the same UTC clock domain sqlite writes
"""

import asyncio
import logging
import sqlite3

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


def _bad_rows(env, n: int, content) -> None:
    """n attacker rows on the chain — small confirmed escrow inflows whose
    sell_quote content is the poison. Row shape mirrors the auditor's
    tested transfers."""
    for i in range(n):
        _add(
            env,
            {
                "tx_hash": "0x" + f"bad{i:059x}",  # keeps the literal 'bad' — the poison filter matches on it
                "sender": T.SELLER_AIT,
                "value": 1,
                "status": "confirmed",
                "block_height": 10,
                "payload": {"sell_quote": content},
            },
        )


def _xpoll(env):
    cfg = esm._exchange_config()
    run(esm._scan_order_locks(cfg, env["chain_height"]))


def _spoll(env):
    cfg = sellmon._sell_config()
    return run(sellmon._scan_escrow_locks(cfg))


def _funded(env):
    return [p for p in env["posts"] if p.get("event") == "order_funded"]


def test_p1_unicode_digit_rows_do_not_block_sell_locks(exchange_env):
    """P1 — the auditor's sell-lane case: 500 ``"²"`` rows then one valid
    sell lock. Pre-fix the valid lock was never read; post-fix the bad
    rows classify terminally in one pass and the lock is recorded."""
    env = exchange_env
    _bad_rows(env, 500, "²")
    lock_hash = "0x" + "aa" * 32
    _add(
        env,
        {
            "tx_hash": lock_hash,
            "sender": T.SELLER_AIT,
            "value": 5 * 36_000_000,
            "status": "confirmed",
            "block_height": 10,
            "payload": {},
        },
    )

    _spoll(env)
    _spoll(env)  # poll 2 admits the rows poll 1 could not fit

    assert bridge_db.get_sell_lock_by_ait_tx_hash(lock_hash) is not None


def test_p2_unicode_digit_rows_do_not_block_order_funding(exchange_env):
    """P2 — the auditor's exchange-lane case with ``"²"`` content."""
    env = exchange_env
    _bad_rows(env, 500, "²")
    oid = T._insert_order(
        env, amount="100", remaining="100", amount_ticks=10**10, remaining_ticks=10**10, seller_eth_address=T.SELLER_ETH
    )
    lock = "0x" + "bb" * 32
    _add(env, T._lock_tx(oid, lock, T.SELLER_AIT, 100 * 36_000_000))

    _xpoll(env)
    _xpoll(env)  # poll 2 admits the rows poll 1 could not fit

    assert _funded(env), "order never funded — the window is starved"


def test_p3_huge_number_rows_do_not_block_order_funding(exchange_env):
    """P3 — the auditor's 30-digit case: parses as int, overflows sqlite."""
    env = exchange_env
    _bad_rows(env, 500, "9" * 30)
    oid = T._insert_order(
        env, amount="100", remaining="100", amount_ticks=10**10, remaining_ticks=10**10, seller_eth_address=T.SELLER_ETH
    )
    lock = "0x" + "cc" * 32
    _add(env, T._lock_tx(oid, lock, T.SELLER_AIT, 100 * 36_000_000))

    _xpoll(env)
    _xpoll(env)  # poll 2 admits the rows poll 1 could not fit

    assert _funded(env), "order never funded — the window is starved"


def test_p4_parser_never_raises_on_sender_content():
    """P4 — unit pins on the arbitration rule itself."""
    assert sellmon.exchange_order_id("²") is None
    assert sellmon.exchange_order_id("9" * 30) is None
    assert sellmon.exchange_order_id(9223372036854775808) is None
    assert sellmon.exchange_order_id(9223372036854775807) == 9223372036854775807
    assert sellmon.exchange_order_id("42") == 42
    assert sellmon.exchange_order_id(42) == 42
    assert sellmon.exchange_order_id("0") is None
    assert sellmon.exchange_order_id(-3) is None


def test_p5_persistent_handler_failure_starves_nothing(exchange_env, monkeypatch):
    """P5 — the structural defense: rows whose handling is refused every
    time (not content — an endpoint/classification failure) must not
    consume the window. 500 persistently-refused rows + a valid order
    lock: the never-attempted valid row outranks the failures on the
    second pass and is funded."""
    env = exchange_env
    _bad_rows(env, 500, "²")
    # the bad rows are persistently REFUSED — the handler's own containment
    # shape for a selective endpoint failure (the auditor's read-only case):
    # never done, always retried, no exception involved.
    real_handler = esm._scan_order_lock_tx

    async def poisoned(cfg, tx, head, stats):
        tx_hash = tx.get("tx_hash") or ""
        if "bad" in tx_hash:
            return False  # permanently refused — the 503-forever shape
        return await real_handler(cfg, tx, head, stats)

    monkeypatch.setattr(esm, "_scan_order_lock_tx", poisoned)
    oid = T._insert_order(
        env, amount="100", remaining="100", amount_ticks=10**10, remaining_ticks=10**10, seller_eth_address=T.SELLER_ETH
    )
    lock = "0x" + "dd" * 32
    _add(env, T._lock_tx(oid, lock, T.SELLER_AIT, 100 * 36_000_000))

    # the fast-retry budget: refusals are retried at poll cadence while
    # attempts <= 3 select at zero delay — the valid lock waits behind
    # them, which is correct: a transient refusal MUST get its retries
    # before backoff judges it persistent
    for _ in range(4):
        _xpoll(env)
    assert not _funded(env), "the fast-retry budget must retry before backing off"

    # the fifth poll: the poison rows now carry 4 attempts — 15s of
    # backoff, unelapsed in the test's instant polls — they leave the
    # due set and the valid lock, the oldest due row, is read at last
    _xpoll(env)
    assert _funded(env), "backed-off rows must free the window for the valid lock"

    # and backoff never drops rows: age the attempt stamps past the
    # delay (the same clock domain the due-selection reads — the test's
    # instant polls cannot otherwise express minutes) and the refusals
    # are retried again, still undone, still owned by the lane
    conn = sqlite3.connect(bridge_db.DB_PATH)
    conn.execute(
        "UPDATE escrow_scan_inbox SET exchange_last_attempt = strftime('%Y-%m-%d %H:%M:%f', 'now', '-2 hours') "
        "WHERE tx_hash LIKE '0xbad%'"
    )
    conn.commit()
    conn.close()
    _xpoll(env)
    conn = sqlite3.connect(bridge_db.DB_PATH)
    row = conn.execute(
        "SELECT COUNT(*), MAX(exchange_attempts) FROM escrow_scan_inbox WHERE exchange_done = 0 AND tx_hash LIKE '0xbad%'"
    ).fetchone()
    conn.close()
    assert row[0] == 500, "backoff must never drop rows — every refused lock is still owed handling"
    assert row[1] >= 5, "a backed-off row that becomes due again must be retried, not abandoned"


def test_p6_backlog_alert_fires_at_depth(exchange_env, caplog):
    """P6 — the auditor's visibility ask: a piling inbox alerts."""
    env = exchange_env
    _bad_rows(env, 500, "²")
    with caplog.at_level(logging.WARNING):
        _xpoll(env)
    crit = [r for r in caplog.records if r.levelno >= logging.CRITICAL and "ESCROW-INBOX-BACKLOG" in r.getMessage()]
    assert crit, "no backlog alert at 500 undone rows"
    assert "exchange" in crit[0].getMessage()


def test_p6b_fresh_rows_do_not_false_alarm_age(exchange_env, caplog):
    """P6b — the age-alert clock domain: created_at is sqlite CURRENT_TIMESTAMP
    (UTC), so a just-inbox row is seconds old, not one host-offset old. A
    timezone-confused age would false-alarm on every fresh backlog row."""
    env = exchange_env
    _bad_rows(env, 3, "²")  # below the depth threshold — only the age rule could fire
    with caplog.at_level(logging.WARNING):
        _xpoll(env)
    age_warnings = [r for r in caplog.records if "oldest undone row" in r.getMessage()]
    assert not age_warnings, f"fresh rows false-alarmed the age rule: {age_warnings[0].getMessage() if age_warnings else ''}"


def test_p7_backoff_selection_semantics(exchange_env):
    """P7 — the due-selection contract at the storage layer: a row inside
    its fast-retry budget stays due; past it the row leaves the selection
    while a fresh row stays due."""
    # the fixture itself initializes the throwaway db this pin reads
    import json as _json

    for h in ("0x" + "e1" * 32, "0x" + "e2" * 32):
        bridge_db.upsert_escrow_scan_inbox([(h, _json.dumps({"tx_hash": h, "payload": {}}), None)])
    hot = "0x" + "e1" * 32

    for _ in range(4):
        bridge_db.record_escrow_inbox_attempt("exchange", hot)

    pending = bridge_db.get_escrow_inbox_pending("exchange")
    hashes = {t.get("tx_hash") for t in pending}
    assert hot not in hashes, "a 4-attempts row must leave the due window"
    assert "0x" + "e2" * 32 in hashes, "a never-attempted row must always be due"

    for _ in range(3):
        bridge_db.record_escrow_inbox_attempt("exchange", "0x" + "e2" * 32)
    pending2 = bridge_db.get_escrow_inbox_pending("exchange")
    assert "0x" + "e2" * 32 in {t.get("tx_hash") for t in pending2}, "the fast-retry budget must keep transients due"


def test_p8_control_single_valid_lock_flows(exchange_env):
    """P8 control — an ordinary order lock funds in one poll."""
    env = exchange_env
    oid = T._insert_order(
        env, amount="100", remaining="100", amount_ticks=10**10, remaining_ticks=10**10, seller_eth_address=T.SELLER_ETH
    )
    lock = "0x" + "ff" * 32
    _add(env, T._lock_tx(oid, lock, T.SELLER_AIT, 100 * 36_000_000))
    _xpoll(env)
    assert _funded(env)
