# ruff: noqa: E402
"""#5020: prepay-refund must never approve an ETH refund for a deposit the
settlement monitor is crediting (or may have credited) — the depositor
would get both the ETH back and the exchange credit.

The arbitration primitive is the deposit status itself: the scan claims
the row (CAS to the posting status) BEFORE posting and the refund's own
CAS refuses anything that is not exactly 'exchange_prepay'. Interleavings
are driven through the real scan + the real admin command against real
DBs, with the endpoint stub writing credits into exchange.db exactly like
the real endpoint does.
"""

import asyncio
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


def _credit_in_exchange_db(env, tx_hash) -> bool:
    conn = sqlite3.connect(env["exchange_db"])
    try:
        row = conn.execute("SELECT 1 FROM prepaid_deposits WHERE eth_tx_hash = ?", (tx_hash,)).fetchone()
    finally:
        conn.close()
    return row is not None


def _deposit_status(tx_hash) -> str:
    return bridge_db.get_deposit_by_tx_hash(tx_hash)["status"]


def _refund_args(tx_hash, confirm=True):
    return SimpleNamespace(tx_hash=tx_hash, note="operator note", operator="op", confirm=confirm)


def _fake_mon(env):
    return SimpleNamespace(_exchange_config=lambda: SimpleNamespace(exchange_db_path=env["exchange_db"]))


async def _run_refund(env, tx_hash, confirm=True) -> int:
    return await admin._cmd_prepay_refund(bridge_db, _fake_mon(env), _refund_args(tx_hash, confirm=confirm))


def _install_endpoint(env, monkeypatch, responder):
    """_post_event seam that mimics the real endpoint: an accepted
    prepaid_credit writes the prepaid_deposits row into exchange.db
    (INSERT OR IGNORE — idempotent like the real handler)."""

    async def _post_event(cfg, payload):
        env["posts"].append(dict(payload))
        if payload.get("event") == "prepaid_credit":
            return await responder(payload)
        return 200, {"ok": True}

    monkeypatch.setattr(esm, "_post_event", _post_event)


def _write_credit(env, payload):
    conn = sqlite3.connect(env["exchange_db"])
    try:
        conn.execute(
            "INSERT OR IGNORE INTO prepaid_deposits (node_address, amount_eth, eth_tx_hash) VALUES (?, ?, ?)",
            (payload["node_address"], str(payload["amount_eth"]), payload["eth_tx_hash"]),
        )
        conn.commit()
    finally:
        conn.close()


def _gate_endpoint(env, monkeypatch):
    """Endpoint whose post suspends until released — the deterministic
    interleaving control. Returns (started, release) asyncio.Events."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def _respond(payload):
        started.set()
        await release.wait()
        _write_credit(env, payload)
        return 200, {"ok": True, "credited": True}

    _install_endpoint(env, monkeypatch, _respond)
    return started, release


class TestPrepayRefundCreditRace:
    """The auditor's three interleavings, driven through the real scan and
    the real admin command (scratch/audit-sell repro shapes)."""

    @pytest.mark.asyncio
    async def test_p1_refund_during_own_post_is_refused(self, exchange_env, monkeypatch):
        """Interleaving 1+2: the refund runs while the scan holds this
        deposit's post. The scan's claim must make the refund refuse; the
        credit then lands and the deposit is never 'rejected' — the
        depositor gets exactly the credit, never both."""
        started, release = _gate_endpoint(exchange_env, monkeypatch)
        insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)
        cfg = esm._exchange_config()

        scan = asyncio.create_task(esm._scan_prepay_credits(cfg, head=1000))
        await asyncio.wait_for(started.wait(), timeout=5)  # scan is mid-post, claim held
        rc = await _run_refund(exchange_env, TX_A)
        release.set()
        await asyncio.wait_for(scan, timeout=5)

        assert rc == 1, "a refund racing the scan's own post must refuse — the claim is held"
        assert _credit_in_exchange_db(exchange_env, TX_A), "the scan's credit still lands"
        assert _deposit_status(TX_A) != "rejected", "never both: the deposit is not refund-marked"

    @pytest.mark.asyncio
    async def test_p2_cas_is_the_final_arbiter_even_with_stale_checks(self, exchange_env, monkeypatch):
        """Interleaving 2 reduced to the primitive: even when the refund's
        exchange.db probe answers with perfectly stale data (no credit
        yet), the CAS must refuse once the scan's claim exists — the claim
        is the only ordering token, not the probe."""
        posted = asyncio.Event()

        async def _respond(payload):
            _write_credit(exchange_env, payload)
            posted.set()
            return 200, {"ok": True, "credited": True}

        _install_endpoint(exchange_env, monkeypatch, _respond)
        insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)
        cfg = esm._exchange_config()

        # The scan runs to completion first: claim -> post -> credit -> terminal.
        await esm._scan_prepay_credits(cfg, head=1000)
        assert _credit_in_exchange_db(exchange_env, TX_A)

        # Now the refund: its probes see a world where the credit exists —
        # but even if they didn't, the status is no longer exchange_prepay,
        # so neither the early read nor the CAS can ever mark it rejected.
        rc = await _run_refund(exchange_env, TX_A)
        assert rc == 1
        assert _deposit_status(TX_A) != "rejected"
        # The primitive itself: even with every probe bypassed, the status
        # machine never lets a credited row re-enter the refundable
        # vocabulary — the terminal state is what closes the release window.
        dep_id = bridge_db.get_deposit_by_tx_hash(TX_A)["id"]
        assert _deposit_status(TX_A) == "exchange_credited"
        assert not bridge_db.update_deposit_status(dep_id, "rejected", expected_statuses={"exchange_prepay"})

    @pytest.mark.asyncio
    async def test_p3_refund_ahead_in_scan_window_never_gets_credited(self, exchange_env, monkeypatch):
        """Interleaving 3: the refund completes on deposit B while the scan
        is still posting an earlier deposit A. When the scan reaches B, its
        claim CAS must fail — B is 'rejected' — so B is never posted and
        never credited. The refund is legitimate here: no post for B was
        ever initiated."""
        started, release = _gate_endpoint(exchange_env, monkeypatch)
        insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)
        insert_exchange_prepay_deposit(TX_B, "0xfrom", Decimal("0.5"), NODE)
        cfg = esm._exchange_config()

        scan = asyncio.create_task(esm._scan_prepay_credits(cfg, head=1000))
        await asyncio.wait_for(started.wait(), timeout=5)  # scan mid-post on the first owed row
        rc = await _run_refund(exchange_env, TX_B)
        release.set()
        await asyncio.wait_for(scan, timeout=5)

        assert rc == 0, "refunding a deposit no post was initiated for is legitimate"
        assert _deposit_status(TX_B) == "rejected"
        posted_hashes = [p.get("eth_tx_hash") for p in exchange_env["posts"] if p.get("event") == "prepaid_credit"]
        assert TX_B not in posted_hashes, "the scan must never post a row the refund claimed"
        assert not _credit_in_exchange_db(exchange_env, TX_B), "never both: B has no exchange credit"
        assert _credit_in_exchange_db(exchange_env, TX_A), "the undisturbed deposit credits normally"

    @pytest.mark.asyncio
    async def test_p4_control_refund_before_scan_succeeds(self, exchange_env, monkeypatch):
        """Control: untouched by any scan, the refund works exactly as
        before — and a later scan never posts the rejected row."""

        async def _respond(payload):
            _write_credit(exchange_env, payload)
            return 200, {"ok": True, "credited": True}

        _install_endpoint(exchange_env, monkeypatch, _respond)
        insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)

        rc = await _run_refund(exchange_env, TX_A)
        assert rc == 0
        assert _deposit_status(TX_A) == "rejected"

        cfg = esm._exchange_config()
        await esm._scan_prepay_credits(cfg, head=1000)
        assert not _credit_in_exchange_db(exchange_env, TX_A)

    @pytest.mark.asyncio
    async def test_p5_control_refund_after_credit_refuses(self, exchange_env, monkeypatch):
        """Control: a deposit the exchange already credited is never
        refunded — the pre-existing guard, unchanged."""

        async def _respond(payload):
            _write_credit(exchange_env, payload)
            return 200, {"ok": True, "credited": True}

        _install_endpoint(exchange_env, monkeypatch, _respond)
        insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)
        cfg = esm._exchange_config()
        await esm._scan_prepay_credits(cfg, head=1000)
        assert _credit_in_exchange_db(exchange_env, TX_A)

        rc = await _run_refund(exchange_env, TX_A)
        assert rc == 1
        assert _deposit_status(TX_A) != "rejected"


class TestClaimLifecycle:
    """The claim's own semantics: what releases it, what keeps it, what
    heals it."""

    @pytest.mark.asyncio
    async def test_p6_transport_ambiguous_post_never_releases_for_refund(self, exchange_env, monkeypatch):
        """A post that fails in transport (exception/timeout — the credit
        MAY have committed server-side before the wire died) keeps the
        claim: the row stays in the posting status across the whole poll,
        the refund refuses, and the next poll's retry converges it to
        credited."""
        calls = {"n": 0}

        async def _respond(payload):
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("wire died after possible server-side commit")
            _write_credit(exchange_env, payload)
            return 200, {"ok": True, "credited": True}

        _install_endpoint(exchange_env, monkeypatch, _respond)
        insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)
        cfg = esm._exchange_config()

        await esm._scan_prepay_credits(cfg, head=1000)
        assert _deposit_status(TX_A) == "exchange_prepay_posting", "ambiguous posts never release the claim"

        rc = await _run_refund(exchange_env, TX_A)
        assert rc == 1, "a maybe-credited deposit is never refundable"
        assert _deposit_status(TX_A) != "rejected"

        # Next poll: the retry is idempotent (INSERT OR IGNORE server-side)
        # and the row converges to its terminal credited state.
        await esm._scan_prepay_credits(cfg, head=1000)
        assert _credit_in_exchange_db(exchange_env, TX_A)
        assert _deposit_status(TX_A) == "exchange_credited"

    @pytest.mark.asyncio
    async def test_p7_clean_refusal_releases_claim_for_later_refund(self, exchange_env, monkeypatch):
        """A definitive endpoint refusal (409 for a seeded node — provably
        no credit written, the handler rolls back) releases the claim
        inside the same poll: the row is exactly as refundable as it was
        pre-fix, because refunding it can never double-pay."""
        from aitbc.crypto.signature_recovery import canonical_address

        conn = sqlite3.connect(exchange_env["exchange_db"])
        try:
            conn.execute(
                "INSERT INTO node_registry (address, label, status) VALUES (?, 'p7-node', 'seeded')",
                (canonical_address(NODE, strict=True),),
            )
            conn.commit()
        finally:
            conn.close()

        async def _respond(payload):
            return 409, {"error": "node_address is not a registered exchange node"}

        _install_endpoint(exchange_env, monkeypatch, _respond)
        insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)
        cfg = esm._exchange_config()

        await esm._scan_prepay_credits(cfg, head=1000)
        assert _deposit_status(TX_A) == "exchange_prepay", "clean refusals release the claim"

        rc = await _run_refund(exchange_env, TX_A)
        assert rc == 0, "a provably-never-credited deposit stays refundable"
        assert _deposit_status(TX_A) == "rejected"
        assert not _credit_in_exchange_db(exchange_env, TX_A)

    @pytest.mark.asyncio
    async def test_p8_stale_claim_self_heals_and_converges(self, exchange_env, monkeypatch):
        """A scan dying mid-post leaves the row in the posting status. The
        next poll treats it as owed work and re-posts — safe because the
        endpoint dedupes by tx hash — converging to credited."""

        async def _respond(payload):
            _write_credit(exchange_env, payload)
            return 200, {"ok": True, "credited": True}

        _install_endpoint(exchange_env, monkeypatch, _respond)
        deposit_id = insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)
        # Simulate the crash remnant: claimed, never posted, no outcome.
        assert bridge_db.update_deposit_status(deposit_id, "exchange_prepay_posting", expected_statuses={"exchange_prepay"})

        cfg = esm._exchange_config()
        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["credited"] == 1, "the stale claim is reclaimed and posted"
        assert _credit_in_exchange_db(exchange_env, TX_A)
        assert _deposit_status(TX_A) == "exchange_credited"

    @pytest.mark.asyncio
    async def test_p9_credited_rows_drop_out_of_reserve_but_posting_stay(self, exchange_env, monkeypatch):
        """Reserve coherence: an in-flight/ambiguous posting row's ETH is
        still owed (the credit is not proven), a credited row's ETH moves
        to the exchange-side liability term."""

        async def _respond(payload):
            raise TimeoutError("ambiguous")

        _install_endpoint(exchange_env, monkeypatch, _respond)
        insert_exchange_prepay_deposit(TX_A, "0xfrom", Decimal("0.5"), NODE)
        cfg = esm._exchange_config()
        await esm._scan_prepay_credits(cfg, head=1000)
        assert bridge_db.get_exchange_prepay_eth_reserve() == Decimal("0.5"), "posting rows still owe the ETH"

        async def _respond_ok(payload):
            _write_credit(exchange_env, payload)
            return 200, {"ok": True, "credited": True}

        _install_endpoint(exchange_env, monkeypatch, _respond_ok)
        await esm._scan_prepay_credits(cfg, head=1000)
        assert bridge_db.get_exchange_prepay_eth_reserve() == Decimal(0), "credited rows drop out of the term"
