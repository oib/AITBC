# ruff: noqa: E402
"""#5152: a refused prepay deposit must never wedge unrefundable — the
scan's terminal-mark write and its claim-release write are two separate
writes, and pre-fix the mark went FIRST: a service stop (or a failed
second write — "database is locked") between them left the row at
'exchange_prepay_posting' WITH the terminal mark. The scan skips marked
rows forever, and prepay-refund/prepay-redrive both refuse the posting
status ("converges on a later poll" — it does not). The depositor's ETH
became unreturnable except by editing the database.

The fix: release first and mark second — the ordering the 409 path
already carries. Every failure position then converges by itself:

- release fails (write 1): row at posting UNMARKED — the scan reclaims
  it next poll (posting is in the scan vocabulary, no mark excludes it)
  and reposts; the refusal repeats deterministically.
- mark fails (write 2): row back at 'exchange_prepay' unmarked — the
  scan reposts next poll (idempotent, deterministically refused) and
  the mark lands on the retry.

The pins drive the real scan against real DBs with one-shot write
faults injected at the exact seams, then assert convergence AND the
auditor's operator surface: prepay-redrive/prepay-refund must accept
the converged row.
"""

import sqlite3
from decimal import Decimal
from types import SimpleNamespace

import pytest

from wallet_app.bridge import bridge_db
from wallet_app.bridge import exchange_settlement_admin as admin
from wallet_app.bridge import exchange_settlement_monitor as esm
from wallet_app.bridge.bridge_db import insert_exchange_prepay_deposit

from apps.wallet.tests.test_exchange_settlement_monitor import exchange_env as _imported_exchange_env

exchange_env = _imported_exchange_env

NODE = "0x5555555555555555555555555555555555555555"
TX_A = "0x" + "aa" * 32
TX_B = "0x" + "bb" * 32
TX_C = "0x" + "cc" * 32
TX_D = "0x" + "dd" * 32


def _deposit_status(tx_hash) -> str:
    return bridge_db.get_deposit_by_tx_hash(tx_hash)["status"]


def _refund_args(tx_hash, confirm=True):
    return SimpleNamespace(tx_hash=tx_hash, note="operator note", operator="op", confirm=confirm)


def _redrive_args(tx_hash):
    return SimpleNamespace(tx_hash=tx_hash, note="operator note", operator="op", confirm=True)


def _fake_mon(env):
    return SimpleNamespace(_exchange_config=lambda: SimpleNamespace(exchange_db_path=env["exchange_db"]))


async def _run_refund(env, tx_hash, confirm=True) -> int:
    return await admin._cmd_prepay_refund(bridge_db, _fake_mon(env), _refund_args(tx_hash, confirm=confirm))


async def _run_redrive(tx_hash) -> int:
    return await admin._cmd_prepay_redrive(bridge_db, _redrive_args(tx_hash))


def _install_refusing_endpoint(env, monkeypatch, status_code=400):
    """A _post_event seam answering prepaid_credit with a deterministic
    refusal — the endpoint rolled back pre-commit, so no credit can ever
    exist for this deposit."""

    async def _post_event(cfg, payload):
        env["posts"].append(dict(payload))
        if payload.get("event") == "prepaid_credit":
            return status_code, {"error": "bad tag"}
        return 200, {"ok": True}

    monkeypatch.setattr(esm, "_post_event", _post_event)


def _fault_once(monkeypatch, namespace, name):
    """One-shot fault on a write seam: the first call raises the auditor's
    'database is locked', later calls pass through to the real write."""
    real = getattr(namespace, name)
    state = {"fired": False}

    def flaky(*args, **kwargs):
        if not state["fired"]:
            state["fired"] = True
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(namespace, name, flaky)
    return state


def _fault_release_once(monkeypatch):
    """One-shot fault on the CLAIM-RELEASE write specifically. The release
    is the only update_deposit_status call with
    expected_statuses={"exchange_prepay_posting"} exactly — the claim's own
    CAS carries the wider vocabulary, so the fault cannot eat the claim
    (a fault that fires on the claim never reaches the write pair this
    row is about — the pin would pass vacuously in both eras)."""
    real = bridge_db.update_deposit_status
    state = {"fired": False}

    def flaky(deposit_id, target, *, expected_statuses=None, **kwargs):
        if not state["fired"] and expected_statuses == {"exchange_prepay_posting"}:
            state["fired"] = True
            raise sqlite3.OperationalError("database is locked")
        return real(deposit_id, target, expected_statuses=expected_statuses, **kwargs)

    monkeypatch.setattr(bridge_db, "update_deposit_status", flaky)
    return state


async def _poll(cfg):
    """One scan pass with per-row write faults contained — the scan's own
    exception propagation is a pre-existing scan-liveness shape outside
    this row's scope; the pins fault ONE write, and the pass continues
    for the assertion path either way."""
    try:
        await esm._scan_prepay_credits(cfg, head=1000)
    except sqlite3.OperationalError:
        pass


def _install_crediting_endpoint(env, monkeypatch):
    """A _post_event seam answering prepaid_credit with 200 and writing
    the credit into exchange.db — INSERT OR IGNORE, idempotent like the
    real endpoint, so the convergence repost is safe."""

    async def _post_event(cfg, payload):
        env["posts"].append(dict(payload))
        if payload.get("event") == "prepaid_credit":
            conn = sqlite3.connect(env["exchange_db"])
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO prepaid_deposits (node_address, amount_eth, eth_tx_hash) VALUES (?, ?, ?)",
                    (payload["node_address"], str(payload["amount_eth"]), payload["eth_tx_hash"]),
                )
                conn.commit()
            finally:
                conn.close()
            return 200, {"ok": True, "credited": True}
        return 200, {"ok": True}

    monkeypatch.setattr(esm, "_post_event", _post_event)


def _credit_in_exchange_db(env, tx_hash) -> bool:
    conn = sqlite3.connect(env["exchange_db"])
    try:
        row = conn.execute("SELECT 1 FROM prepaid_deposits WHERE eth_tx_hash = ?", (tx_hash,)).fetchone()
    finally:
        conn.close()
    return row is not None


class TestPrepayClaimStuck:
    @pytest.mark.asyncio
    async def test_p1_400_release_write_fails_row_converges(self, exchange_env, monkeypatch):
        """P1 — the auditor's dead end verbatim: a 400-refused deposit whose
        SECOND write (pre-fix: the claim release) fails once. Pre-fix the
        terminal mark is already down, so the row wedges at
        'exchange_prepay_posting' forever — the scan's mark exclusion
        never revisits it, redrive/refund refuse, the ETH is stuck.
        Post-fix the release is the FIRST write: its failure leaves the
        row posting but UNMARKED, the next poll reclaims and converges
        it — and both admin commands accept the converged row."""
        _install_refusing_endpoint(exchange_env, monkeypatch, 400)
        insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)
        cfg = esm._exchange_config()

        fault = _fault_release_once(monkeypatch)
        await _poll(cfg)  # the faulted pass
        assert fault["fired"], "the release-write fault must have fired — pin setup"
        # The row is mid-fault-shape now; either way it must NOT be terminal yet.

        await _poll(cfg)  # the converging pass
        assert _deposit_status(TX_A) == "exchange_prepay", (
            f"row must converge back to exchange_prepay, got {_deposit_status(TX_A)} — "
            "pre-fix this wedges at exchange_prepay_posting with the terminal mark down"
        )
        assert bridge_db.monitor_mark(f"credit:{TX_A}") is not None, "the terminal mark must land on convergence"

        # The auditor's operator surface: both commands accept the converged row.
        assert await _run_redrive(TX_A) == 0, "prepay-redrive must accept the converged row"
        assert await _run_refund(exchange_env, TX_A) == 0, "prepay-refund must accept the converged row"

    @pytest.mark.asyncio
    async def test_p2_400_mark_write_fails_row_converges(self, exchange_env, monkeypatch):
        """P2 — the other fault position: the terminal-mark write fails
        once. Post-fix that is the second write: the release already
        landed, so the row sits at 'exchange_prepay' unmarked and the
        next poll reposts (a deterministic refusal — idempotent, never a
        credit) and converges. Both-era convergence shape — pre-fix the
        same fault hits the FIRST write, which also converges — the pin
        exists to lock the failure-position algebra, not to discriminate."""
        _install_refusing_endpoint(exchange_env, monkeypatch, 400)
        insert_exchange_prepay_deposit(TX_B, "0xfrom", Decimal("0.5"), NODE)
        cfg = esm._exchange_config()

        fault = _fault_once(monkeypatch, esm, "insert_monitor_mark")
        await _poll(cfg)
        assert fault["fired"], "the mark-write fault must have fired — pin setup"

        await _poll(cfg)
        assert _deposit_status(TX_B) == "exchange_prepay"
        assert bridge_db.monitor_mark(f"credit:{TX_B}") is not None
        assert await _run_refund(exchange_env, TX_B) == 0

    @pytest.mark.asyncio
    async def test_p3_malformed_tag_release_write_fails_converges(self, exchange_env, monkeypatch):
        """P3 — the malformed-tag path carries the same write pair (mark
        then release pre-fix) without any endpoint post at all. The same
        release-fault must converge the same way."""
        insert_exchange_prepay_deposit(TX_C, "0xfrom", Decimal("0.5"), "")
        cfg = esm._exchange_config()

        fault = _fault_release_once(monkeypatch)
        await _poll(cfg)
        assert fault["fired"], "the release-write fault must have fired — pin setup"

        await _poll(cfg)
        assert _deposit_status(TX_C) == "exchange_prepay"
        assert bridge_db.monitor_mark(f"credit:{TX_C}") is not None
        assert await _run_refund(exchange_env, TX_C) == 0

    @pytest.mark.asyncio
    async def test_p4_clean_400_control_converges_first_pass(self, exchange_env, monkeypatch):
        """P4 — both-eras control: a clean 400 refusal with no faults
        converges in one pass — terminal mark down, row back at
        'exchange_prepay', both admin commands accept. The reorder must
        not change the no-fault outcome at all."""
        _install_refusing_endpoint(exchange_env, monkeypatch, 400)
        insert_exchange_prepay_deposit(TX_D, "0xfrom", Decimal("0.5"), NODE)
        cfg = esm._exchange_config()

        await esm._scan_prepay_credits(cfg, head=1000)
        assert _deposit_status(TX_D) == "exchange_prepay"
        mark = bridge_db.monitor_mark(f"credit:{TX_D}")
        assert mark is not None and mark["outcome"] == "rejected"
        assert await _run_redrive(TX_D) == 0
        assert await _run_refund(exchange_env, TX_D) == 0

    @pytest.mark.asyncio
    async def test_p5_posting_row_without_mark_refund_still_refuses(self, exchange_env, monkeypatch):
        """P5 — doctrine control: the reorder must not weaken the #5020
        in-flight protection. A row genuinely AT 'exchange_prepay_posting'
        (a credit post in flight or ambiguous) is still refused by
        prepay-refund — the fault-window rows this fix creates are
        unmarked-and-converging, but a live posting row is never
        refundable. Both eras."""
        insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)
        bridge_db.update_deposit_status(
            bridge_db.get_deposit_by_tx_hash(TX_A)["id"],
            "exchange_prepay_posting",
            expected_statuses={"exchange_prepay"},
        )
        assert await _run_refund(exchange_env, TX_A) == 1, "a live posting row must still be refused"
        assert await _run_redrive(TX_A) == 1, "a live posting row must still be refused by redrive"

    @pytest.mark.asyncio
    async def test_p6_credited_release_write_fails_converges(self, exchange_env, monkeypatch):
        """P6 — the credited path carries the same write pair (its release
        is itself the terminal write). A release fault pre-fix wedges the
        row posting-and-marked — cosmetically dead forever even though the
        credit exists. Post-fix the fault leaves the row posting but
        UNMARKED: the next poll reclaims, reposts (idempotent — INSERT OR
        IGNORE server-side), and the row converges terminal
        'exchange_credited'. The reorder is uniform across all three
        terminal-mark sites; this pin defends the credited one."""
        _install_crediting_endpoint(exchange_env, monkeypatch)
        insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)
        cfg = esm._exchange_config()

        fault = _fault_release_once(monkeypatch)
        await _poll(cfg)
        assert fault["fired"], "the release-write fault must have fired — pin setup"

        await _poll(cfg)
        assert _deposit_status(TX_A) == "exchange_credited", (
            f"row must converge terminal exchange_credited, got {_deposit_status(TX_A)} — "
            "pre-fix this wedges at exchange_prepay_posting with the credited mark down"
        )
        assert _credit_in_exchange_db(exchange_env, TX_A), "the credit must exist exactly once"
        assert bridge_db.monitor_mark(f"credit:{TX_A}") is not None
        # exactly one credit row despite the repost — idempotency verified, not assumed
        conn = sqlite3.connect(exchange_env["exchange_db"])
        try:
            count = conn.execute("SELECT COUNT(*) FROM prepaid_deposits WHERE eth_tx_hash = ?", (TX_A,)).fetchone()[0]
        finally:
            conn.close()
        assert count == 1
