"""#5091 AUDIT-BM-RESTORED-LEDGER-PAYS-AGAIN-1 — chain-evidence dedup.

The defect: after a restore of an older ``bridge_deposits.db`` the scan
cursor rolls back with it, ``process_deposit`` dedups only against the
local row, and the payout envelope carries only ``{"amount": ...}`` —
nothing on chain says which deposit a payout belongs to. Every deposit
paid after the backup is paid again, automatically, at the first polls.

The direction (auditor-suggested): the payout payload carries the deposit
hash (signed into the envelope, so the link on chain is irrefutable), and
before any first send the payout account's chain history is scanned for a
sealed payout already carrying that hash. A match is adopted — the row
records the chain truth (COMPLETED, chain hash) and alerts, because a
match means a restore happened — instead of paying again. Scan failure or
incompleteness fails closed: defer, never guess. Legacy payouts carry no
reference, so a pre-fix payment still cannot be detected — that gap is
deliberately runbook territory (#5096/#5097), and crucially no
recipient+amount heuristic may substitute for it (P7).
"""

import os
import sys
from decimal import Decimal
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor
from bridge_monitor.storage import (
    BridgeDepositStatus,
    create_deposit,
    get_deposit,
    update_deposit,
)

PAYOUT = "0x" + "b" * 40
RECIPIENT = "0x" + "d" * 40
DEP = "0xdepAAA" + "0" * 56  # the deposit's ETH-side hash


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", PAYOUT)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    monkeypatch.setenv("AITBC_CHAIN_ID", "bc-test")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    m._db_path = db_path
    return m


def _chain_tx(tx_id, *, deposit_ref=None, recipient=RECIPIENT, status="confirmed", sealed=True, amount=999):
    """A /rpc/transactions row from the payout account."""
    payload = {"amount": amount}
    if deposit_ref is not None:
        payload["deposit"] = deposit_ref
    return {
        "transaction_id": tx_id,
        "tx_hash": f"0xchain{tx_id:058x}",
        "nonce": tx_id,
        "block_height": 1000 + tx_id if sealed else None,
        "status": status,
        "type": "TRANSFER",
        "sender": PAYOUT,
        "recipient": recipient,
        "value": amount,
        "fee": 360000,
        "payload": payload,
    }


class _Resp:
    def __init__(self, rows, status_code=200):
        self.status_code = status_code
        self._rows = rows

    def json(self):
        return self._rows

    @property
    def text(self):
        return str(self._rows)


def _scan_http(rows, *, fail=False):
    """httpx.get stand-in answering the payout-account scan; any other URL
    assertion is the pins' business — everything else is patched away."""

    def fake_get(url, params=None, timeout=None, **kw):
        if fail:
            return _Resp([], status_code=500)
        if "rpc/transactions" in str(url):
            return _Resp(rows)
        return _Resp([], status_code=404)

    return fake_get


def _drive_first_sight(monitor, dep_hash=DEP, scan_rows=(), scan_fail=False):
    """Run process_deposit with every non-scan seam patched: pricing fixed,
    build/post spied. Returns (build_mock, post_mock)."""
    with (
        patch.object(monitor, "parse_ait_recipient", return_value=RECIPIENT),
        patch.object(monitor, "_compute_amount_and_gate", return_value=(Decimal("10"), "3000", "0.5")),
        patch.object(monitor, "_payout_in_flight", return_value=False),
        patch.object(monitor, "_head_height", return_value=100),
        patch.object(monitor, "_build_signed_transfer", return_value={"type": "TRANSFER", "nonce": 1}) as build,
        patch.object(monitor, "_post_signed_tx", return_value="0xposted") as post,
        patch.object(monitor, "_payout_wallet_balance", return_value=10**30),
        patch.object(monitor, "_record_exchange_prepay", return_value=False),
        patch("httpx.Client.get", side_effect=_scan_http(list(scan_rows), fail=scan_fail)),
    ):
        monitor.process_deposit(dep_hash, "0xfrom", Decimal("0.01"), "0xdata")
    return build, post


def _plant_retry_row(dep_hash=DEP):
    create_deposit(dep_hash, "0xfrom", "0.01", RECIPIENT)
    update_deposit(dep_hash, ait_amount="10", status=BridgeDepositStatus.PENDING_RETRY, signed_tx="")


def _drive_retry(monitor, scan_rows=(), scan_fail=False):
    with (
        patch.object(monitor, "_payout_in_flight", return_value=False),
        patch.object(monitor, "_head_height", return_value=100),
        patch.object(monitor, "_build_signed_transfer", return_value={"type": "TRANSFER", "nonce": 1}) as build,
        patch.object(monitor, "_post_signed_tx", return_value="0xposted") as post,
        patch.object(monitor, "_payout_wallet_balance", return_value=10**30),
        patch("httpx.Client.get", side_effect=_scan_http(list(scan_rows), fail=scan_fail)),
    ):
        monitor.process_retry_queue()
    return build, post


class TestChainDedupDefect:
    def test_p1_restored_first_sight_does_not_repay(self, monitor):
        """The auditor's repro exactly: the ledger backup predates the
        deposit entirely — no local row — but the payout for it sealed on
        chain carrying the deposit reference. The re-scanned deposit must
        NOT pay again; the row is adopted to the chain truth."""
        rows = [_chain_tx(7, deposit_ref=DEP)]
        build, post = _drive_first_sight(monitor, scan_rows=rows)
        assert build.call_count == 0, "a fresh payout envelope was constructed for an already-paid deposit"
        assert post.call_count == 0, "SECOND PAYOUT BROADCAST — the restore double-pay defect verbatim"
        dep = get_deposit(DEP)
        assert dep is not None and dep["status"] == BridgeDepositStatus.COMPLETED.value, (
            f"row must adopt the chain truth (COMPLETED), got {dep and dep['status']}"
        )
        assert "0xchain" in (dep["ait_tx_hash"] or ""), "adoption must record the chain payout hash as evidence"

    def test_p2_restored_retry_row_does_not_repay(self, monitor):
        """The auditor's second case: the backup has the row still
        pending_retry — the retry path re-pays it. Same chain shape, same
        required outcome through the retry machinery."""
        _plant_retry_row()
        rows = [_chain_tx(7, deposit_ref=DEP)]
        build, post = _drive_retry(monitor, scan_rows=rows)
        assert post.call_count == 0, "SECOND PAYOUT BROADCAST from the retry path"
        dep = get_deposit(DEP)
        assert dep["status"] == BridgeDepositStatus.COMPLETED.value, (
            f"retry row must adopt the chain truth, got {dep['status']}"
        )

    def test_p3_unpaid_deposit_pays_and_carries_ref(self, monitor):
        """Both-ways control: a clean scan — payouts exist but none carries
        this deposit's reference — pays exactly once, and the constructed
        envelope payload carries the deposit reference (the schema half)."""
        rows = [_chain_tx(7, deposit_ref="0xsomeOTHERdep" + "0" * 48), _chain_tx(6)]
        captured = {}

        def spy_build(self, to_address, amount, **kw):
            captured["kw"] = kw
            return {"type": "TRANSFER", "nonce": 1, "payload": {"amount": 1, "deposit": kw.get("deposit_ref")}}

        with (
            patch.object(monitor, "parse_ait_recipient", return_value=RECIPIENT),
            patch.object(monitor, "_compute_amount_and_gate", return_value=(Decimal("10"), "3000", "0.5")),
            patch.object(monitor, "_payout_in_flight", return_value=False),
            patch.object(monitor, "_head_height", return_value=100),
            patch.object(BridgeMonitor, "_build_signed_transfer", spy_build),
            patch.object(monitor, "_post_signed_tx", return_value="0xposted") as post,
            patch.object(monitor, "_payout_wallet_balance", return_value=10**30),
            patch.object(monitor, "_record_exchange_prepay", return_value=False),
            patch("httpx.Client.get", side_effect=_scan_http(rows)),
        ):
            monitor.process_deposit(DEP, "0xfrom", Decimal("0.01"), "0xdata")
        dep = get_deposit(DEP)
        assert dep["status"] == BridgeDepositStatus.SUBMITTED.value, (
            f"clean-scan deposit must pay normally: {dep['status']} — {dep['error_message']}"
        )
        assert post.call_count == 1
        assert captured.get("kw", {}).get("deposit_ref") == DEP, (
            f"the payout builder must receive the deposit reference; got kwargs {captured.get('kw')}"
        )

    def test_p4_scan_failure_fails_closed(self, monitor):
        """Scan unavailable → the deposit must NOT pay (fail closed), must
        not terminate either — it defers, and pays once the scan heals."""
        build, post = _drive_first_sight(monitor, scan_fail=True)
        assert post.call_count == 0, "payout executed with the dedup scan unavailable — fail-open"
        dep = get_deposit(DEP)
        assert dep["status"] != BridgeDepositStatus.FAILED.value, "scan failure must not kill the row"
        # scan heals: the retry pass pays (aging past the deferral window —
        # same harness pattern as #5062's completion pin)
        import sqlite3

        conn = sqlite3.connect(monitor._db_path)
        conn.execute("UPDATE eth_deposits SET next_retry_at = '2020-01-01T00:00:00' WHERE tx_hash = ?", (DEP,))
        conn.commit()
        conn.close()
        build2, post2 = _drive_retry(monitor, scan_rows=[])
        dep = get_deposit(DEP)
        assert dep["status"] == BridgeDepositStatus.SUBMITTED.value, (
            f"deposit must complete once the scan heals: {dep['status']} — {dep['error_message']}"
        )

    def test_p5_sealed_failed_payout_does_not_adopt(self, monitor):
        """A chain payout carrying the reference that SEALED-FAILED moved no
        value — the deposit is genuinely unpaid and must be paid."""
        rows = [_chain_tx(7, deposit_ref=DEP, status="failed")]
        build, post = _drive_first_sight(monitor, scan_rows=rows)
        dep = get_deposit(DEP)
        assert dep["status"] == BridgeDepositStatus.SUBMITTED.value, (
            f"a reverted payout is no payment — deposit must pay: {dep['status']} — {dep['error_message']}"
        )

    def test_p6_recipient_mismatch_holds_without_paying(self, monitor):
        """The reference matches but the money went elsewhere — impossible
        through honest operation, so neither adopt (the deposit is unpaid
        in any meaningful sense) nor blindly re-pay: hold for review
        (defer, non-terminal) and never construct."""
        rows = [_chain_tx(7, deposit_ref=DEP, recipient="0x" + "f" * 40)]
        build, post = _drive_first_sight(monitor, scan_rows=rows)
        assert post.call_count == 0, "paid despite the chain evidence pointing at a different recipient"
        dep = get_deposit(DEP)
        assert dep["status"] != BridgeDepositStatus.COMPLETED.value, "adopted a payout that went to someone else"
        assert dep["status"] != BridgeDepositStatus.FAILED.value, "the hold must be reviewable, not terminal"

    def test_p7_legacy_payout_without_ref_does_not_block(self, monitor):
        """No recipient+amount heuristic: a legacy payout — same recipient,
        same amount, no reference in the payload — proves nothing (repeat
        payments are legitimate), so the deposit still pays. This pin binds
        the deliberate scope cut: pre-fix payouts stay runbook territory."""
        rows = [_chain_tx(7)]  # legacy shape, same recipient and amount as any repeat
        build, post = _drive_first_sight(monitor, scan_rows=rows)
        dep = get_deposit(DEP)
        assert dep["status"] == BridgeDepositStatus.SUBMITTED.value, (
            f"legitimate repeat payment blocked by a recipient+amount heuristic: {dep['status']}"
        )

    def test_p10_real_envelope_payload_carries_ref(self, monitor):
        """The schema half at the REAL builder (the P3 spy replaces it, so
        it cannot bind the payload write): the signed envelope's payload
        carries the deposit reference — signed in, so the chain record is
        irrefutable — and legacy no-ref construction stays clean."""
        account = {"address": PAYOUT, "nonce": 5, "balance": "0"}

        def fake_get(url, params=None, timeout=None, **kw):
            if "rpc/account" in str(url):
                return _Resp(account)
            return _Resp([], status_code=404)

        with patch("httpx.Client.get", side_effect=fake_get):
            tx = monitor._build_signed_transfer(RECIPIENT, Decimal("10"), deposit_ref=DEP)
        assert tx is not None, "real builder failed under the harness"
        assert tx["payload"].get("deposit") == DEP, (
            f"payload lacks the deposit reference — after a restore nothing on chain proves this payment: {tx['payload']}"
        )
        with patch("httpx.Client.get", side_effect=fake_get):
            tx2 = monitor._build_signed_transfer(RECIPIENT, Decimal("10"))
        assert tx2 is not None and "deposit" not in tx2["payload"], "ref-less construction must stay clean"

    def test_p9_match_on_a_later_page_is_found(self, monitor):
        """Liveness for real accounts: the payout account's history exceeds
        one 500-row page — the matching payout sits on page 2. The complete-
        history walk must page back (a full first page is not 'incomplete
        forever'), or every payout on a busy account would defer forever."""
        page1 = [_chain_tx(4000 - i, deposit_ref="0xother" + f"{i:03d}" + "0" * 48) for i in range(500)]
        page2 = [_chain_tx(7, deposit_ref=DEP), _chain_tx(6)]

        def paged_get(url, params=None, timeout=None, **kw):
            if "rpc/transactions" not in str(url):
                return _Resp([], status_code=404)
            before = (params or {}).get("before_id")
            if before is None:
                return _Resp(page1)
            return _Resp(page2)

        with (
            patch.object(monitor, "parse_ait_recipient", return_value=RECIPIENT),
            patch.object(monitor, "_compute_amount_and_gate", return_value=(Decimal("10"), "3000", "0.5")),
            patch.object(monitor, "_payout_in_flight", return_value=False),
            patch.object(monitor, "_head_height", return_value=100),
            patch.object(monitor, "_build_signed_transfer", return_value={"type": "TRANSFER", "nonce": 1}) as build,
            patch.object(monitor, "_post_signed_tx", return_value="0xposted") as post,
            patch.object(monitor, "_payout_wallet_balance", return_value=10**30),
            patch.object(monitor, "_record_exchange_prepay", return_value=False),
            patch("httpx.Client.get", side_effect=paged_get),
        ):
            monitor.process_deposit(DEP, "0xfrom", Decimal("0.01"), "0xdata")
        assert build.call_count == 0, "an envelope was constructed despite the page-2 proof of payment"
        assert post.call_count == 0, "paged history not walked — the page-2 proof of payment was missed"
        dep = get_deposit(DEP)
        assert dep["status"] == BridgeDepositStatus.COMPLETED.value, (
            f"the page-2 match must adopt: {dep['status']} — {dep['error_message']}"
        )

    def test_p8_unsealed_ref_match_defers(self, monitor):
        """A mempool/unsealed tx carrying the reference is money possibly in
        motion — parallel construction is exactly how double-pays happen —
        so the deposit defers quietly until the seal sweep adjudicates."""
        rows = [_chain_tx(7, deposit_ref=DEP, sealed=False)]
        build, post = _drive_first_sight(monitor, scan_rows=rows)
        assert post.call_count == 0, "parallel payout constructed while a matching envelope is unsealed"
        dep = get_deposit(DEP)
        assert dep["status"] != BridgeDepositStatus.COMPLETED.value, "unsealed is not proof of payment"
