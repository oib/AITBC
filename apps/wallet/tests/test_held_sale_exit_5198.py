"""#5198 AUDIT-WALLET-HELD-SALE-NO-EXIT-1 — operator exits for scan-held sales.

The defect verbatim (auditor matrix, sell lane):

| Held sale                  | confirm-swept | requeue | resweep --lane refund              | resweep --lane settle           |
|----------------------------|---------------|---------|------------------------------------|---------------------------------|
| Never paid                 | refused       | refused | AIT goes back                      | accepted, then nothing happens  |
| ETH paid, AIT not settled  | refused       | refused | accepted: AIT goes back on top     | accepted, then nothing happens  |
| ETH paid, AIT settled      | refused       | refused | refused                            | refused                         |

A scan-held sale parks at needs_review_sweep before anything was signed —
no sweep intent, no recorded ETH leg — so none of the operator commands,
all built for rows with a recorded transfer, fit it:

1. no command puts a held sale back to normal payment (false alarm =
   cancelled sale);
2. the refund is accepted without warning even when the scan FOUND the
   payment — the hash is in the row's error text but
   ``_refund_target_release_refusal`` passes rows without a recorded
   payment trivially;
3. resweep --lane settle lands the row at 'released' where it stalls
   forever (the release outcome verify has nothing recorded to verify);
4. a fully finished sale cannot be closed at all.

The exchange lane's redrive shares points 2 and 3.

Pins below reproduce the auditor's matrix rows verbatim plus the wanted
exits: resume-release (back to normal payment), record-release (record
the chain-checked payment, then the AIT settles or the row closes),
scan-evidence refund refusal, and the settle-lane refusal for rows never
proven paid.

Harness: command-level through the real ``sell_admin.main`` argv path
(mirror of test_sell_admin.admin_env, plus a scriptable ETH chain for the
record-release verification), direct gate drives for the scan-gate
override, and the light direct-call harness for the exchange lane
(test_exchange_settlement_admin_3114 shape).
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from aitbc.security.encryption import encrypt_value
from aitbc.utils import ait_to_units
from wallet_app.bridge import bridge_db
from wallet_app.bridge.bridge_release_gate import ReserveHeldError as _ReserveHeldError
from wallet_app.bridge import exchange_settlement_admin as xadmin
from wallet_app.bridge import sell_admin as admin
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge import sell_escrow_settlement as ses
from wallet_app.bridge.bridge_db import (
    get_sell_lock_by_ait_tx_hash,
    init_db,
    insert_sell_lock,
    update_sell_lock_status,
)

TEST_ESCROW_KEY = "0x" + "22" * 32
_ESCROW_PASSWORD = "test-escrow-pass"
TEST_TREASURY = "0x3333333333333333333333333333333333333333"
SHOP_AIT = "0x4444444444444444444444444444444444444444"
SHOP_ETH = "0x5555555555555555555555555555555555555555"
BRIDGE_WALLET = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
LOCK_HASH = "0x" + "ab" * 32
PAY_HASH = "0x" + "cd" * 32
SEALED_HASH = "0x" + "77" * 32
_SIG = "de" * 65

SCAN_MATCH_ERROR = (
    f"first-release restore scan verdict match — sealed payment {PAY_HASH} to {SHOP_ETH} already exists"
    "; held for operator reconciliation"
)
SCAN_CAPHIT_ERROR = "first-release restore scan verdict cap_hit; held for operator reconciliation"


def _escrow_address() -> str:
    from eth_keys import keys as eth_keys

    return eth_keys.PrivateKey(bytes.fromhex("22" * 32)).public_key.to_checksum_address()


def _escrow_scan_page_stub(state):
    """Page-level scan stub driving the real scan machinery (mirror of the
    test_sell_admin shape)."""

    async def _transfers_page(address: str, *, limit: int, before_id: int | None = None) -> list[dict]:
        txs = state.setdefault("transfers", [])
        for pos, t in enumerate(txs):
            t.setdefault("transaction_id", pos + 1)
        rows = [t for t in txs if before_id is None or t["transaction_id"] < before_id]
        return sorted(rows, key=lambda t: -t["transaction_id"])[:limit]

    return _transfers_page


def _eth_rpc_stub(state):
    """Scriptable ETH chain for the record-release verification — receipts,
    tx objects, blocks."""

    async def _eth_rpc(method: str, params: list[Any]) -> Any:
        if state.get("rpc_errors"):
            raise RuntimeError("eth endpoint unreachable")
        if method == "eth_getTransactionReceipt":
            return state["receipts"].get(params[0])
        if method == "eth_getTransactionByHash":
            return state["eth_txs"].get(params[0])
        if method == "eth_blockNumber":
            return hex(state.get("head", 500))
        if method == "eth_getTransactionCount":
            return hex(state.get("nonce", 7))
        if method == "eth_estimateGas":
            return hex(21_000)
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(1_700_000_000), "transactions": []}
        raise AssertionError(f"unexpected eth_rpc call {method}")

    return _eth_rpc


@pytest.fixture
def admin_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Mirror of test_sell_admin.admin_env plus the ETH-chain stub the
    record-release verification reads."""
    db_path = tmp_path / "bridge.db"
    escrow = _escrow_address()
    wallet_file = tmp_path / "escrow.json"
    wallet_file.write_text(json.dumps({"address": escrow, "private_key": encrypt_value(TEST_ESCROW_KEY, _ESCROW_PASSWORD)}))
    wallet_file.chmod(0o600)
    monkeypatch.setattr(sellmon, "_check_key_slot_file", lambda *a, **k: None)
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    (cred_dir / "sell-escrow-pass").write_text(_ESCROW_PASSWORD + "\n")
    env_file = tmp_path / "ops.env"
    env_file.write_text("# test env — nothing to load\n")

    for key in (
        "AIT_SELL_ESCROW",
        "SELL_ESCROW_WALLET_PATH",
        "SELL_ESCROW_CREDENTIAL_FILE",
        "SELL_TREASURY_ADDRESS",
        "CHAIN_ID",
        "BLOCKCHAIN_RPC_URL",
        "CREDENTIALS_DIRECTORY",
        "SELL_ESCROW_ENABLED",
        "BLOCKCHAIN_MODE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("AIT_SELL_ESCROW", escrow)
    monkeypatch.setenv("SELL_ESCROW_WALLET_PATH", str(wallet_file))
    monkeypatch.setenv("SELL_TREASURY_ADDRESS", TEST_TREASURY)
    monkeypatch.setenv("CHAIN_ID", "ait-testnet")
    monkeypatch.setenv("BLOCKCHAIN_RPC_URL", "http://localhost:0")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))

    state: dict[str, Any] = {
        "escrow_nonce": 0,
        "escrow_balance": Decimal("1000"),
        "transfers": [],
        "ait_sends": [],
        "receipts": {},
        "eth_txs": {},
        "head": 500,
    }

    async def _account_view(address: str) -> tuple[int, Decimal]:
        return int(state["escrow_nonce"]), Decimal(str(state["escrow_balance"]))

    async def _no_escrow_below(address: str, before_id: int) -> list[dict]:
        return []

    async def _broadcast(tx: dict) -> str:
        state["ait_sends"].append(tx)
        return "0x" + "ff" * 32

    async def _fetch_tx(tx_hash: str) -> dict | None:
        canon = state.setdefault("canonical_txs", {})
        if tx_hash in canon:
            return canon[tx_hash]
        return {"tx_hash": tx_hash, "status": "confirmed", "block_height": 1, "block_hash": None}

    async def _height() -> int:
        return int(state.get("chain_height", 1000))

    monkeypatch.setattr(sellmon, "_account_view", _account_view)
    monkeypatch.setattr(sellmon, "_fetch_transfers_page", _escrow_scan_page_stub(state))
    monkeypatch.setattr(sellmon, "_fetch_escrow_below", _no_escrow_below)
    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _fetch_tx)
    monkeypatch.setattr(sellmon, "_broadcast_ait_tx", _broadcast)
    monkeypatch.setattr(sellmon, "_chain_height", _height)
    monkeypatch.setattr(sellmon, "_db_initialized", False)
    ses._inbound_absent_counts.clear()

    from wallet_app.bridge import bridge_withdraw_monitor as wdm

    monkeypatch.setattr(wdm, "_eth_rpc", _eth_rpc_stub(state))
    monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", BRIDGE_WALLET)

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        state["escrow"] = escrow
        state["db_path"] = db_path
        state["env_file"] = env_file
        yield state


def _run(state: dict, argv: list[str]) -> int:
    return admin.main(["--env-file", str(state["env_file"]), "--db", str(state["db_path"]), *argv])


def _seed_scan_held(
    tx: str = LOCK_HASH,
    *,
    error: str | None = SCAN_MATCH_ERROR,
    eth: Decimal | None = Decimal("0.001"),
    ait: Decimal = Decimal("10"),
) -> str:
    """A scan-held row: needs_review_sweep, pre-release shape — no ETH leg,
    no sweep intent — exactly what the restore scan parks."""
    insert_sell_lock(
        ait_tx_hash=tx,
        shop_ait_address=SHOP_AIT,
        shop_eth_address=SHOP_ETH,
        amount_ait=ait,
        eth_amount=eth,
        quote_id=None,
        status="needs_review_sweep",
        locked_height=900,
        error=error,
    )
    return tx


def _mark_scan_column(tx: str, verdict: str) -> None:
    """Write the first_release_scan marker by direct SQL — era-tolerant:
    a pre-fix schema lacks the column and the write no-ops, leaving the
    error text as the only evidence (the auditor's repro shape)."""
    conn = sqlite3.connect(str(bridge_db.DB_PATH))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(bridge_sell_locks)")}
    if "first_release_scan" in cols:
        conn.execute("UPDATE bridge_sell_locks SET first_release_scan = ? WHERE ait_tx_hash = ?", (verdict, tx))
        conn.commit()
    conn.close()


def _paid_eth_tx(
    state: dict,
    *,
    sender: str = BRIDGE_WALLET,
    recipient: str = SHOP_ETH,
    amount_wei: int = 10**15,
    nonce: int = 11,
    tx_hash: str = PAY_HASH,
    sealed: bool = True,
    success: bool = True,
) -> None:
    """Script a chain-verified ETH payment into the stub chain."""
    state["eth_txs"][tx_hash] = {
        "hash": tx_hash,
        "from": sender,
        "to": recipient,
        "value": hex(amount_wei),
        "nonce": hex(nonce),
        "blockNumber": hex(420) if sealed else None,
    }
    if sealed:
        state["receipts"][tx_hash] = {
            "transactionHash": tx_hash,
            "status": "0x1" if success else "0x0",
            "blockNumber": hex(420),
        }


def _sealed_settle_outflow(sell_ref: str, ait: Decimal = Decimal("10"), nonce: int = 3) -> dict:
    return {
        "tx_hash": SEALED_HASH,
        "sender": _escrow_address(),
        "recipient": TEST_TREASURY,
        "value": ait_to_units(ait),
        "payload": {"amount": ait_to_units(ait), "sell_ref": sell_ref, "reason": "sell_settle"},
        "block_height": 950,
        "nonce": nonce,
        "status": "confirmed",
        "type": "TRANSFER",
    }


# ---------------------------------------------------------------------------
# The auditor's matrix rows verbatim — resweep lanes on scan-held rows
# ---------------------------------------------------------------------------


def test_p1_resweep_settle_refuses_scan_held_row_without_eth_leg(admin_env, capsys):
    """Auditor matrix row 1/2 col 4 verbatim: today resweep --lane settle is
    ACCEPTED on a scan-held row and then nothing happens — the row lands at
    'released' with no recorded ETH leg and stalls. The correct behavior is
    a refusal pointing at record-release / resume-release: a settle pays
    treasury for a sale never proven paid."""
    _seed_scan_held()
    rc = _run(admin_env, ["resweep", LOCK_HASH, "--lane", "settle", "--confirm", "--note", "x"])
    out = capsys.readouterr().out
    assert rc != 0, f"settle-resweep of a scan-held row must refuse, got rc={rc}: {out}"
    assert "record-release" in out
    row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
    assert row["status"] == "needs_review_sweep"  # untouched


def test_p2_resweep_refund_still_works_without_scan_match_evidence(admin_env, capsys):
    """The attestation pathway on non-match evidence: a scan-held row whose
    hold carries no found payment — the cap_hit shape — proceeds to
    refund_pending when the operator attests --scan-evidence-checked. New
    behavior (the flag does not exist pre-fix); P17 is the lane's true
    both-eras control for the no-evidence refund path."""
    _seed_scan_held(error=SCAN_CAPHIT_ERROR)
    rc = _run(
        admin_env,
        ["resweep", LOCK_HASH, "--lane", "refund", "--scan-evidence-checked", "--confirm", "--note", "checked"],
    )
    out = capsys.readouterr().out
    assert rc == 0, f"refund-resweep with the scan-evidence attestation must proceed: {out}"
    row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
    assert row["status"] == "refund_pending"


def test_p3_resweep_refund_refuses_scan_match_evidence(admin_env, capsys):
    """Auditor defect 2 verbatim: the refund is accepted without warning
    even though the scan FOUND the payment — 'AIT goes back on top of the
    ETH'. The refund lane must refuse while scan evidence marks the row."""
    _seed_scan_held()
    _mark_scan_column(LOCK_HASH, "match")
    rc = _run(admin_env, ["resweep", LOCK_HASH, "--lane", "refund", "--confirm", "--note", "x"])
    out = capsys.readouterr().out
    assert rc != 0, f"refund on scan-match evidence must refuse, got rc={rc}: {out}"
    assert "scan" in out.lower()
    row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
    assert row["status"] == "needs_review_sweep"


def test_p4_scan_evidence_override_lets_operator_refund_after_checking(admin_env, capsys):
    """The escape: the operator checked the scan evidence is not a real
    payment (an unrelated transfer, a false positive) — the explicit
    --scan-evidence-checked attestation admits the refund."""
    _seed_scan_held()
    _mark_scan_column(LOCK_HASH, "match")
    rc = _run(
        admin_env,
        ["resweep", LOCK_HASH, "--lane", "refund", "--scan-evidence-checked", "--confirm", "--note", "evidence is unrelated"],
    )
    out = capsys.readouterr().out
    assert rc == 0, f"override-attested refund must proceed: {out}"
    row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
    assert row["status"] == "refund_pending"


# ---------------------------------------------------------------------------
# resume-release — back to normal payment
# ---------------------------------------------------------------------------


def test_p5_resume_release_writes_locked_and_clearance(admin_env, capsys):
    """The wanted exit 1: a false-alarm held sale goes back to normal
    payment. resume-release writes 'locked' plus the durable operator
    clearance the scan gate respects, with the audit stamp."""
    _seed_scan_held()
    _mark_scan_column(LOCK_HASH, "match")
    rc = _run(admin_env, ["resume-release", LOCK_HASH, "--confirm", "--note", "checked — no such payment"])
    out = capsys.readouterr().out
    assert rc == 0, f"resume-release must succeed on a scan-held row: {out}"
    row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
    assert row["status"] == "locked"
    assert row.get("first_release_scan") == "operator_cleared"
    assert row["resolved_by"]
    assert row["operator_note"] == "checked — no such payment"


def test_p6_resume_release_dry_run_writes_nothing(admin_env, capsys):
    _seed_scan_held()
    rc = _run(admin_env, ["resume-release", LOCK_HASH])
    capsys.readouterr()
    assert rc == 0
    row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
    assert row["status"] == "needs_review_sweep"  # dry-run — untouched


def test_p7_resume_release_refuses_non_scan_held_shapes(admin_env, capsys):
    """resume-release fits only the pre-release scan-held shape: a row with
    a recorded ETH leg or a sweep intent belongs to the other verbs."""
    # recorded eth leg — not a scan-held shape
    insert_sell_lock(
        ait_tx_hash="0x" + "e1" * 32,
        shop_ait_address=SHOP_AIT,
        shop_eth_address=SHOP_ETH,
        amount_ait=Decimal("10"),
        eth_amount=Decimal("0.001"),
        quote_id=None,
        status="needs_review_sweep",
        locked_height=900,
        error="x",
    )
    update_sell_lock_status("0x" + "e1" * 32, "needs_review_sweep", eth_tx_hash="0x" + "99" * 32, release_nonce=4)
    rc = _run(admin_env, ["resume-release", "0x" + "e1" * 32, "--confirm", "--note", "x"])
    out = capsys.readouterr().out
    assert rc != 0
    assert "ETH leg" in out or "eth" in out.lower()

    # sweep intent recorded — belongs to confirm-swept/requeue/resweep
    blob = json.dumps(
        {
            "to": TEST_TREASURY,
            "amount": "1",
            "nonce": 5,
            "payload": {"sell_ref": LOCK_HASH, "reason": "sell_settle"},
            "signature": _SIG,
        }
    )
    _seed_scan_held()
    update_sell_lock_status(LOCK_HASH, "needs_review_sweep", escrow_out_nonce=5, escrow_out_tx=blob)
    rc = _run(admin_env, ["resume-release", LOCK_HASH, "--confirm", "--note", "x"])
    out = capsys.readouterr().out
    assert rc != 0
    assert "intent" in out.lower()


# ---------------------------------------------------------------------------
# record-release — record the chain-checked payment, settle or close
# ---------------------------------------------------------------------------


def test_p8_record_release_released_path_records_eth_facts(admin_env, capsys):
    """Wanted exit 2, the dead-timeline-paid case: the operator points at
    the payment; the command re-verifies it on chain (sealed, success,
    sender the bridge wallet, recipient the shop) and records it. With no
    sealed settle outflow the row goes to 'released' — the machine's own
    settle sweep can now prove the outcome and pays the treasury."""
    _seed_scan_held()
    _paid_eth_tx(admin_env)
    rc = _run(admin_env, ["record-release", LOCK_HASH, "--tx", PAY_HASH, "--confirm", "--note", "verified on chain"])
    out = capsys.readouterr().out
    assert rc == 0, f"record-release must succeed: {out}"
    row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
    assert row["status"] == "released"
    assert row["eth_tx_hash"] == PAY_HASH
    assert row["release_nonce"] == 11
    # the un-stall proof: the release outcome verify now answers 'sent',
    # exactly what _handle_released needs to drive the settle sweep
    outcome, _reason = asyncio.run(ses._verify_sell_release_outcome(row))
    assert outcome == "sent"


def test_p9_record_release_closes_finished_sale_settled(admin_env, capsys):
    """Auditor defect 4: the fully finished sale — ETH paid AND the AIT
    settle sealed in the dead timeline — cannot be closed today.
    record-release finds the sealed settle outflow carrying the sell_ref
    and closes the row settled with the real hash."""
    _seed_scan_held()
    _paid_eth_tx(admin_env)
    admin_env["transfers"].append(_sealed_settle_outflow(LOCK_HASH))
    rc = _run(admin_env, ["record-release", LOCK_HASH, "--tx", PAY_HASH, "--confirm", "--note", "both legs on chain"])
    out = capsys.readouterr().out
    assert rc == 0, f"record-release must close the finished sale: {out}"
    row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
    assert row["status"] == "settled"
    assert row["eth_tx_hash"] == PAY_HASH
    assert row["settle_tx_hash"] == SEALED_HASH


def test_p10_record_release_chain_verification_refusals(admin_env, capsys):
    """The command verifies, never trusts: wrong recipient, wrong sender,
    failed receipt, unknown tx all refuse and write nothing."""
    _seed_scan_held()
    # wrong recipient
    _paid_eth_tx(admin_env, recipient="0x" + "99" * 20)
    rc = _run(admin_env, ["record-release", LOCK_HASH, "--tx", PAY_HASH, "--confirm", "--note", "x"])
    capsys.readouterr()
    assert rc != 0
    assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    # wrong sender (not the bridge wallet)
    admin_env["receipts"].clear()
    admin_env["eth_txs"].clear()
    _paid_eth_tx(admin_env, sender="0x" + "88" * 20)
    rc = _run(admin_env, ["record-release", LOCK_HASH, "--tx", PAY_HASH, "--confirm", "--note", "x"])
    capsys.readouterr()
    assert rc != 0

    # failed receipt
    admin_env["receipts"].clear()
    admin_env["eth_txs"].clear()
    _paid_eth_tx(admin_env, success=False)
    rc = _run(admin_env, ["record-release", LOCK_HASH, "--tx", PAY_HASH, "--confirm", "--note", "x"])
    capsys.readouterr()
    assert rc != 0

    # unknown tx entirely
    admin_env["receipts"].clear()
    admin_env["eth_txs"].clear()
    rc = _run(admin_env, ["record-release", LOCK_HASH, "--tx", PAY_HASH, "--confirm", "--note", "x"])
    capsys.readouterr()
    assert rc != 0
    assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"


def test_p11_record_release_fails_closed_when_outflow_scan_unreachable(admin_env, capsys):
    """Writing 'released' arms the settle sweep — that is only honest when
    the settle is proven NOT already sealed. An unreadable scan is no
    proof: the command refuses rather than risk a double AIT payment."""
    _seed_scan_held()
    _paid_eth_tx(admin_env)

    async def _broken_page(address: str, *, limit: int, before_id: int | None = None) -> list[dict]:
        raise RuntimeError("scan endpoint unreachable")

    # the scan seam broken — the outflow check cannot prove anything
    import wallet_app.bridge.sell_escrow_monitor as sm

    original = sm._fetch_transfers_page
    sm._fetch_transfers_page = _broken_page
    try:
        rc = _run(admin_env, ["record-release", LOCK_HASH, "--tx", PAY_HASH, "--confirm", "--note", "x"])
    finally:
        sm._fetch_transfers_page = original
    out = capsys.readouterr().out
    assert rc != 0, f"an inconclusive outflow scan must refuse: {out}"
    assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"


# ---------------------------------------------------------------------------
# scan-gate: the operator clearance is durable + the verdict is recorded
# ---------------------------------------------------------------------------


def test_p12_scan_gate_runs_for_cleared_row_covers_prior_evidence(tmp_path, monkeypatch):
    """#5243 re-authored: the attestation no longer switches the scan off —
    absolute suppression is exactly the restored-backup double-pay shape (a
    payment sealing after the approval the backup carries would never be
    seen). The scan RUNS for an operator-cleared row; what the attestation
    covers is exactly the evidence the operator could have looked at — a
    match sealed strictly before the attestation proceeds, one sealed after
    holds as if unapproved."""
    from wallet_app.bridge import bridge_release_gate as gate
    from wallet_app.bridge import bridge_withdraw_monitor as wdm
    from wallet_app.bridge import sell_escrow_settlement as ses

    db_path = tmp_path / "bridge.db"
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        insert_sell_lock(
            ait_tx_hash=LOCK_HASH,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.001"),
            status="needs_review_sweep",
            locked_height=900,
        )
        conn = sqlite3.connect(str(db_path))
        # the attestation time is the pinned variable — written explicitly;
        # production derives it in the db layer on the approval write
        conn.execute(
            "UPDATE bridge_sell_locks SET first_release_scan = 'operator_cleared', "
            "first_release_scan_at = '2026-12-01T12:00:00+00:00' WHERE ait_tx_hash = ?",
            (LOCK_HASH,),
        )
        conn.commit()
        conn.close()

        scan_calls: list[dict] = []
        evidence = {"ts": 1796212800.0}  # 2026-12-02T12:00:00Z — AFTER the attestation

        async def _scan(*a: Any, **k: Any) -> dict:
            scan_calls.append({"a": a, "k": k})
            return {"verdict": "match", "tx_hash": "0x" + "ee" * 32, "evidence_ts": evidence["ts"], "detail": "x"}

        async def _block(height: int) -> dict:
            return {"height": height, "timestamp": "2026-11-01T00:00:00+00:00"}

        async def _rpc(method: str, params: list) -> str:
            return hex(5000)

        monkeypatch.setattr(gate, "scan_first_release_evidence", _scan)
        monkeypatch.setattr(ses, "_fetch_block_by_height", _block)
        monkeypatch.setattr(wdm, "_eth_rpc", _rpc)

        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        # post-attestation evidence — the operator never saw it: HOLDS,
        # exactly as if unapproved. The scan demonstrably ran.
        with pytest.raises(_ReserveHeldError) as held:
            asyncio.run(gate._sell_first_release_restore_gate(row, Decimal("0.001")))
        assert "held" in str(held.value).lower()
        assert len(scan_calls) == 1, "the scan must RUN for an operator-cleared row — no more absolute skip"

        # pre-attestation evidence — what the operator looked at: covered.
        # (the first hold overwrote the verdict column with 'match' — the
        # designed lifecycle — so the operator's attestation is re-written
        # exactly as resume-release would stamp it)
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "UPDATE bridge_sell_locks SET first_release_scan = 'operator_cleared', "
            "first_release_scan_at = '2026-12-01T12:00:00+00:00' WHERE ait_tx_hash = ?",
            (LOCK_HASH,),
        )
        conn.commit()
        conn.close()
        evidence["ts"] = 1796029200.0  # 2026-11-30T09:00:00Z — before the attestation
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        asyncio.run(gate._sell_first_release_restore_gate(row, Decimal("0.001")))
        assert len(scan_calls) == 2, "the scan runs again — the approval governs coverage, not execution"


def test_p13_scan_gate_records_match_marker_on_hold(tmp_path, monkeypatch):
    """The machine-readable evidence: when the scan holds on a match the row
    records first_release_scan='match' — the refund refusal and the operator
    surface read the column, not just the error prose."""
    db_path = tmp_path / "bridge.db"
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        insert_sell_lock(
            ait_tx_hash=LOCK_HASH,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.001"),
            quote_id=None,
            status="locked",
            locked_height=900,
            error=None,
        )
        from wallet_app.bridge import bridge_release_gate as gate
        from wallet_app.bridge import bridge_withdraw_monitor as wdm

        async def _scan_match(*a: Any, **k: Any) -> dict:
            return {"verdict": "match", "tx_hash": PAY_HASH, "detail": "x"}

        async def _block(height: int) -> dict:
            return {"height": height, "timestamp": "2026-12-01T00:00:00+00:00"}

        async def _head(*a: Any) -> str:
            return hex(500)

        monkeypatch.setattr(gate, "scan_first_release_evidence", _scan_match)
        monkeypatch.setattr(ses, "_fetch_block_by_height", _block)
        monkeypatch.setattr(wdm, "_eth_rpc", lambda m, p: _head())
        monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", BRIDGE_WALLET)

        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        with pytest.raises(gate.ReserveHeldError):
            asyncio.run(gate._sell_first_release_restore_gate(row, Decimal("0.001")))
        held = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert held["status"] == "needs_review_sweep"
        assert held.get("first_release_scan") == "match"


def test_p14_scan_gate_still_scans_unmarked_rows(tmp_path, monkeypatch):
    """CONTROL (both eras): an unmarked row with matching payment evidence
    is scanned and held exactly as before — the override is opt-in per row,
    never a blanket bypass."""
    db_path = tmp_path / "bridge.db"
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        insert_sell_lock(
            ait_tx_hash=LOCK_HASH,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.001"),
            quote_id=None,
            status="locked",
            locked_height=900,
            error=None,
        )
        from wallet_app.bridge import bridge_release_gate as gate
        from wallet_app.bridge import bridge_withdraw_monitor as wdm

        scanned: list[bool] = []

        async def _scan_match(*a: Any, **k: Any) -> dict:
            scanned.append(True)
            return {"verdict": "match", "tx_hash": PAY_HASH, "detail": "x"}

        async def _block(height: int) -> dict:
            return {"height": height, "timestamp": "2026-12-01T00:00:00+00:00"}

        monkeypatch.setattr(gate, "scan_first_release_evidence", _scan_match)
        monkeypatch.setattr(ses, "_fetch_block_by_height", _block)
        monkeypatch.setattr(wdm, "_eth_rpc", lambda m, p: asyncio.sleep(0, result=hex(500)))
        monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", BRIDGE_WALLET)

        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        with pytest.raises(gate.ReserveHeldError):
            asyncio.run(gate._sell_first_release_restore_gate(row, Decimal("0.001")))
        assert scanned, "the scan must run for unmarked rows"
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"


# ---------------------------------------------------------------------------
# Exchange lane — redrive shares defects 2 and 3; parallel exits
# ---------------------------------------------------------------------------

X_BUYER = "0x" + "11" * 20
X_SELLER = "0x" + "22" * 20
X_SELLER_ETH = "0x" + "44" * 20
X_TREASURY = "0x" + "33" * 20
X_LOCK = "0x" + "ab" * 32
X_PAY = "0x" + "ce" * 32
X_SCAN_ERROR = (
    f"first-release restore scan verdict match — sealed payment {X_PAY} to {X_SELLER_ETH} already exists"
    "; held for operator reconciliation"
)


@pytest.fixture
def xledger(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge.db")
    monkeypatch.setattr(bridge_db, "DB_PATH", db_path)
    bridge_db.init_db()
    return db_path


def _xinsert(**over):
    args = {
        "kind": "trade",
        "ref_id": 1,
        "buy_order_id": 10,
        "sell_order_id": 20,
        "buyer_address": X_BUYER,
        "seller_address": X_SELLER,
        "seller_eth_address": X_SELLER_ETH,
        "amount_ait": Decimal("5"),
        "eth_amount": Decimal("0.0005"),
        "fee_ait": Decimal("0.01"),
        "lock_tx_hash": X_LOCK,
    }
    args.update(over)
    return bridge_db.insert_exchange_settlement(args.pop("kind"), args.pop("ref_id"), **args)


def _x_by_id(settlement_id):
    conn = sqlite3.connect(bridge_db.DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.execute("SELECT * FROM exchange_settlements WHERE id = ?", (settlement_id,))
    r = cur.fetchone()
    conn.close()
    return dict(r) if r else None


def _x_scan_held(error: str = X_SCAN_ERROR):
    """A scan-held exchange trade row: needs_review_sweep, no ETH leg, no
    sweep intent — the pre-release park shape."""
    sid = _xinsert()
    bridge_db.update_exchange_settlement(sid, "needs_review_sweep", error=error, expected_statuses={"locked"})
    return sid


def _x_mark_scan_column(sid: str, verdict: str) -> None:
    conn = sqlite3.connect(bridge_db.DB_PATH)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(exchange_settlements)")}
    if "first_release_scan" in cols:
        conn.execute("UPDATE exchange_settlements SET first_release_scan = ? WHERE id = ?", (verdict, sid))
        conn.commit()
    conn.close()


def _x_cfg_ns():
    return SimpleNamespace(escrow=SimpleNamespace(treasury_address=X_TREASURY, escrow_address="0x" + "55" * 20), seal_depth=3)


def _x_fake_mon():
    return SimpleNamespace(_exchange_config=lambda: _x_cfg_ns())


def _x_fake_drv(find=None):
    drv = SimpleNamespace()

    async def _find(cfg, nonce, to, amount, ref):
        return await find(cfg, nonce, to, amount, ref) if find else None

    drv._find_escrow_outflow = _find
    return drv


def _x_fake_sellmon(account_nonce):
    sellmon_fake = SimpleNamespace()

    async def _view(address):
        return account_nonce, Decimal("10")

    sellmon_fake._account_view = _view
    return sellmon_fake


def _x_args(**kw):
    defaults = {
        "ref": None,
        "lane": None,
        "confirm": False,
        "note": None,
        "operator": "testop",
        "tx": None,
        "scan_evidence_checked": False,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def test_p15_exchange_redrive_refund_refuses_scan_match_evidence(xledger, capsys):
    """Auditor point 2, exchange lane verbatim: redrive's refund lane is
    accepted on a scan-held trade row although the scan found the ETH
    payment — AIT goes back on top of the ETH. Must refuse."""
    sid = _x_scan_held()
    _x_mark_scan_column(sid, "match")
    rc = asyncio.run(
        xadmin._cmd_redrive(
            bridge_db,
            _x_fake_mon(),
            _x_fake_drv(),
            _x_fake_sellmon(8),
            _x_args(ref=sid, lane="refund", confirm=True, note="x"),
        )
    )
    out = capsys.readouterr().out
    assert rc != 0, f"redrive refund on scan-match evidence must refuse: {out}"
    assert _x_by_id(sid)["status"] == "needs_review_sweep"


def test_p16_exchange_redrive_settle_refuses_without_eth_leg(xledger, capsys):
    """Auditor point 3, exchange lane verbatim: redrive --lane settle lands
    the row at 'released' and it stays there — no ETH hash recorded,
    nothing drives the settle. Must refuse with the record-release
    pointer: a settle pays for a trade never proven paid."""
    sid = _x_scan_held()
    rc = asyncio.run(
        xadmin._cmd_redrive(
            bridge_db,
            _x_fake_mon(),
            _x_fake_drv(),
            _x_fake_sellmon(8),
            _x_args(ref=sid, lane="settle", confirm=True, note="x"),
        )
    )
    out = capsys.readouterr().out
    assert rc != 0, f"redrive settle without a recorded ETH leg must refuse: {out}"
    assert "record-release" in out
    assert _x_by_id(sid)["status"] == "needs_review_sweep"


def test_p17_exchange_redrive_refund_works_without_scan_evidence(xledger, capsys):
    """CONTROL: a no-evidence held trade row (cap_hit shape, no column)
    keeps the refund exit — the refusal is evidence-driven, never a
    blanket block. Uses the override attestation."""
    sid = _x_scan_held(error="first-release restore scan verdict cap_hit; held for operator reconciliation")
    rc = asyncio.run(
        xadmin._cmd_redrive(
            bridge_db,
            _x_fake_mon(),
            _x_fake_drv(),
            _x_fake_sellmon(8),
            _x_args(ref=sid, lane="refund", confirm=True, note="checked", scan_evidence_checked=True),
        )
    )
    out = capsys.readouterr().out
    assert rc == 0, f"redrive refund without scan-match evidence must proceed: {out}"
    assert _x_by_id(sid)["status"] == "refund_pending"


def _x_paid_eth_tx(state: dict, **over) -> None:
    """Script the dead timeline's payment into the exchange pin chain."""
    facts = {
        "hash": X_PAY,
        "from": BRIDGE_WALLET,
        "to": X_SELLER_ETH,
        "value": hex(5 * 10**14),
        "nonce": hex(11),
        "blockNumber": hex(420),
    }
    facts.update(over)
    state["eth_txs"][X_PAY] = facts
    state["receipts"][X_PAY] = {"transactionHash": X_PAY, "status": "0x1", "blockNumber": hex(420)}


@pytest.fixture
def xchain(monkeypatch):
    """ETH-chain + escrow-scan seams for the exchange record-release pins."""
    state: dict[str, Any] = {"receipts": {}, "eth_txs": {}, "outflows": []}
    from wallet_app.bridge import bridge_withdraw_monitor as wdm

    async def _eth_rpc(method: str, params: list[Any]) -> Any:
        if method == "eth_getTransactionReceipt":
            return state["receipts"].get(params[0])
        if method == "eth_getTransactionByHash":
            return state["eth_txs"].get(params[0])
        if method == "eth_blockNumber":
            return hex(500)
        raise AssertionError(f"unexpected eth_rpc call {method}")

    monkeypatch.setattr(wdm, "_eth_rpc", _eth_rpc)
    monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", BRIDGE_WALLET)

    async def _transfers_page(address: str, *, limit: int, before_id: int | None = None) -> list[dict]:
        txs = state["outflows"]
        for pos, t in enumerate(txs):
            t.setdefault("transaction_id", pos + 1)
        rows = [t for t in txs if before_id is None or t["transaction_id"] < before_id]
        return sorted(rows, key=lambda t: -t["transaction_id"])[:limit]

    monkeypatch.setattr(sellmon, "_fetch_transfers_page", _transfers_page)
    return state


def _x_settle_outflows(sid: str, amount_ait: Decimal = Decimal("5"), fee_ait: Decimal = Decimal("0.01")) -> list[dict]:
    """Both dead-timeline settle legs sealed: amount→buyer, fee→treasury."""
    leg1 = {
        "tx_hash": "0x" + "5e" * 32,
        "sender": "0x" + "55" * 20,
        "recipient": X_BUYER,
        "payload": {"exs_ref": sid, "reason": "exchange_settle"},
        "status": "confirmed",
        "type": "TRANSFER",
    }
    leg2 = {
        "tx_hash": "0x" + "fe" * 32,
        "sender": "0x" + "55" * 20,
        "recipient": X_TREASURY,
        "payload": {"exs_ref": sid, "reason": "exchange_settle_fee"},
        "status": "confirmed",
        "type": "TRANSFER",
    }
    return [leg1, leg2]


def test_p18_exchange_resume_release_writes_locked_and_clearance(xledger, xchain, capsys):
    """Parallel exit 1, exchange lane: the false-alarm scan-held trade goes
    back to normal payment — 'locked' plus the durable operator clearance."""
    sid = _x_scan_held()
    _x_mark_scan_column(sid, "match")
    rc = asyncio.run(
        xadmin._cmd_resume_release(bridge_db, _x_fake_mon(), _x_args(ref=sid, confirm=True, note="checked — false alarm"))
    )
    out = capsys.readouterr().out
    assert rc == 0, f"exchange resume-release must succeed: {out}"
    row = _x_by_id(sid)
    assert row["status"] == "locked"
    assert row.get("first_release_scan") == "operator_cleared"


def test_p19_exchange_record_release_released_path(xledger, xchain, capsys):
    """Parallel exit 2: chain-verified payment recorded; no settle legs on
    chain — the row goes to 'released' with the ETH facts so the machine's
    own outcome verify drives the settle sweep."""
    sid = _x_scan_held()
    _x_paid_eth_tx(xchain)
    rc = asyncio.run(
        xadmin._cmd_record_release(
            bridge_db, _x_fake_mon(), _x_args(ref=sid, tx=X_PAY, confirm=True, note="verified on chain")
        )
    )
    out = capsys.readouterr().out
    assert rc == 0, f"exchange record-release must succeed: {out}"
    row = _x_by_id(sid)
    assert row["status"] == "released"
    assert row["eth_tx_hash"] == X_PAY
    assert row["release_nonce"] == 11


def test_p20_exchange_record_release_closes_finished_trade(xledger, xchain, capsys):
    """The finished dead-timeline trade: both settle legs sealed — the row
    closes settled with both leg hashes recorded."""
    sid = _x_scan_held()
    _x_paid_eth_tx(xchain)
    xchain["outflows"].extend(_x_settle_outflows(sid))
    rc = asyncio.run(
        xadmin._cmd_record_release(
            bridge_db, _x_fake_mon(), _x_args(ref=sid, tx=X_PAY, confirm=True, note="both legs on chain")
        )
    )
    out = capsys.readouterr().out
    assert rc == 0, f"exchange record-release must close the finished trade: {out}"
    row = _x_by_id(sid)
    assert row["status"] == "settled"
    assert row["settle_ait_tx_hash"] == "0x" + "5e" * 32
    assert row["settle_fee_tx_hash"] == "0x" + "fe" * 32


def test_p21_exchange_record_release_refuses_partial_legs(xledger, xchain, capsys):
    """One settle leg sealed, the other missing — a partial completion the
    command must not improvise on: refuse with the detail for operator
    escalation rather than double-pay the sealed leg."""
    sid = _x_scan_held()
    _x_paid_eth_tx(xchain)
    xchain["outflows"].append(_x_settle_outflows(sid)[0])  # leg1 only
    rc = asyncio.run(xadmin._cmd_record_release(bridge_db, _x_fake_mon(), _x_args(ref=sid, tx=X_PAY, confirm=True, note="x")))
    out = capsys.readouterr().out
    assert rc != 0, f"a partial-leg chain state must refuse: {out}"
    assert _x_by_id(sid)["status"] == "needs_review_sweep"


def test_p22_exchange_scan_gate_runs_for_cleared_row_covers_prior(xledger, monkeypatch):
    """#5243 re-authored, exchange lane: same contract as the sell lane —
    the scan RUNS for the attested row; evidence sealed before the
    attestation is covered, evidence sealed after it holds."""
    from wallet_app.bridge import bridge_release_gate as gate
    from wallet_app.bridge import bridge_withdraw_monitor as wdm
    from wallet_app.bridge import sell_escrow_monitor as sellmon

    sid = _xinsert()
    conn = bridge_db._connect_db()
    conn.execute(
        "UPDATE exchange_settlements SET first_release_scan = 'operator_cleared', "
        "first_release_scan_at = '2026-12-01T12:00:00+00:00' WHERE id = ?",
        (sid,),
    )
    conn.commit()
    conn.close()

    scan_calls: list[dict] = []
    evidence = {"ts": 1796212800.0}  # 2026-12-02T12:00:00Z — after the attestation

    async def _scan(*a: Any, **k: Any) -> dict:
        scan_calls.append({"a": a, "k": k})
        return {"verdict": "match", "tx_hash": X_PAY, "evidence_ts": evidence["ts"], "detail": "x"}

    async def _tx(h: str) -> dict:
        return {"tx_hash": h, "block_height": 700, "status": "confirmed"}

    async def _block(height: int) -> dict:
        return {"height": height, "timestamp": "2026-11-01T00:00:00+00:00"}

    async def _rpc(method: str, params: list) -> str:
        return hex(5000)

    monkeypatch.setattr(gate, "scan_first_release_evidence", _scan)
    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _tx)
    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _block)
    monkeypatch.setattr(wdm, "_eth_rpc", _rpc)

    row = _x_by_id(sid)
    row["lock_tx_hash"] = X_LOCK
    with pytest.raises(_ReserveHeldError) as held:
        asyncio.run(gate._exchange_first_release_restore_gate(row, X_SELLER_ETH, Decimal("0.0005")))
    assert "held" in str(held.value).lower()
    assert len(scan_calls) == 1, "the scan must RUN for an operator-cleared row — no more absolute skip"

    # the first hold overwrote the verdict column — the attestation is
    # re-written exactly as the operator's renewed approval would stamp it
    conn = bridge_db._connect_db()
    conn.execute(
        "UPDATE exchange_settlements SET first_release_scan = 'operator_cleared', "
        "first_release_scan_at = '2026-12-01T12:00:00+00:00' WHERE id = ?",
        (sid,),
    )
    conn.commit()
    conn.close()
    evidence["ts"] = 1796029200.0  # 2026-11-30T09:00:00Z — before the attestation, covered
    row = _x_by_id(sid)
    asyncio.run(gate._exchange_first_release_restore_gate(row, X_SELLER_ETH, Decimal("0.0005")))
    assert len(scan_calls) == 2, "the scan runs again — coverage, not execution, is what the approval governs"


def test_p23_exchange_scan_gate_records_match_marker(xledger, monkeypatch):
    """The exchange hold writes the machine-readable verdict column."""
    sid = _xinsert()
    from wallet_app.bridge import bridge_release_gate as gate
    from wallet_app.bridge import bridge_withdraw_monitor as wdm

    async def _scan_match(*a: Any, **k: Any) -> dict:
        return {"verdict": "match", "tx_hash": X_PAY, "detail": "x"}

    async def _tx(h: str) -> dict:
        return {"tx_hash": h, "block_height": 700, "status": "confirmed"}

    async def _block(height: int) -> dict:
        return {"height": height, "timestamp": "2026-12-01T00:00:00+00:00"}

    async def _head(*a: Any) -> str:
        return hex(500)

    monkeypatch.setattr(gate, "scan_first_release_evidence", _scan_match)
    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _tx)
    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _block)
    monkeypatch.setattr(wdm, "_eth_rpc", lambda m, p: _head())
    monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", BRIDGE_WALLET)

    row = _x_by_id(sid)
    with pytest.raises(gate.ReserveHeldError):
        asyncio.run(gate._exchange_first_release_restore_gate(row, X_SELLER_ETH, Decimal("0.0005")))
    held = _x_by_id(sid)
    assert held["status"] == "needs_review_sweep"
    assert held.get("first_release_scan") == "match"
