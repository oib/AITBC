"""#5156 AUDIT-BM-FAILOVER-OTHER-ACCOUNT-PAYS-AGAIN-1 — cross-account dedup.

The defect: the chain-evidence scan (#5091) reads only the CONFIGURED
payout account's history. On failover to a host with its own payout
account plus an older restored ledger, payouts the previous account
sealed after the backup are invisible — the verdict reads "unpaid" and
every such deposit is paid a second time, both payouts carrying the same
deposit reference.

The fix: the payout accounts form a history. Every service start appends
the configured account to ``payout_account_history`` in the shared ledger
state (bootstrapped from the pre-upgrade ``payout_account`` key — exactly
what a restored older ledger still carries), and the dedup scan unions
the chain history of every account in that history (plus the configured
and legacy-key accounts, belt and braces). A payment sealed from ANY
former account is found and adopted; a scan failure for ANY account in
the union fails closed because the missing slice may hide the proof.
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
    get_deposit,
    get_monitor_state,
    set_monitor_state,
)

OLD = "0x" + "e" * 40  # the pre-failover payout account
NEW = "0x" + "b" * 40  # the failover host's own payout account (configured)
RECIPIENT = "0x" + "d" * 40
DEP = "0xdepCCC" + "0" * 56


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", NEW)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    monkeypatch.setenv("AITBC_CHAIN_ID", "bc-test")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    m._db_path = db_path
    return m


def _chain_tx(tx_id, *, sender, deposit_ref=None, recipient=RECIPIENT, status="confirmed", sealed=True):
    payload = {"amount": 999}
    if deposit_ref is not None:
        payload["deposit"] = deposit_ref
    return {
        "transaction_id": tx_id,
        "tx_hash": f"0xchain{tx_id:058x}",
        "nonce": tx_id,
        "block_height": 1000 + tx_id if sealed else None,
        "status": status,
        "type": "TRANSFER",
        "sender": sender,
        "recipient": recipient,
        "value": 999,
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


def _scan_by_sender(rows_by_sender, fail_senders=()):
    """httpx.get stand-in answering the per-sender payout-account scans."""

    def fake_get(url, params=None, timeout=None, **kw):
        if "rpc/transactions" in str(url):
            sender = str((params or {}).get("sender") or "").lower()
            for fs in fail_senders:
                if sender == fs.lower():
                    return _Resp([], status_code=500)
            for key, rows in rows_by_sender.items():
                if sender == key.lower():
                    return _Resp(list(rows))
            return _Resp([])
        return _Resp([], status_code=404)

    return fake_get


def _publish(monitor):
    """Run the boot-time payout-account publish the service loop performs."""
    monitor._publish_payout_account_state()


def _drive_first_sight(monitor, dep_hash=DEP, scan_fake=None):
    with (
        patch.object(monitor, "parse_ait_recipient", return_value=RECIPIENT),
        patch.object(monitor, "_compute_amount_and_gate", return_value=(Decimal("10"), "3000", "0.5")),
        patch.object(monitor, "_payout_in_flight", return_value=False),
        patch.object(monitor, "_head_height", return_value=100),
        patch.object(monitor, "_build_signed_transfer", return_value={"type": "TRANSFER", "nonce": 1}) as build,
        patch.object(monitor, "_post_signed_tx", return_value="0xposted") as post,
        patch.object(monitor, "_payout_wallet_balance", return_value=10**30),
        patch.object(monitor, "_record_exchange_prepay", return_value=False),
        patch("httpx.Client.get", side_effect=scan_fake),
    ):
        monitor.process_deposit(dep_hash, "0xfrom", Decimal("0.01"), "0xdata")
    return build, post


def _plant_restored_legacy_state():
    """The pre-boot failover shape: the restored older ledger still notes
    the OLD payout account in the legacy state key — the only evidence the
    copy carries — and no history key at all (pre-upgrade backup)."""
    set_monitor_state("payout_account", OLD.lower())


def _plant_post_boot_state():
    """The scan-time truth after a post-fix boot on the failover host: the
    legacy key overwritten to the configured account, the history carrying
    both. Scenario pins plant this directly so their pre-fix failure
    demonstrates the scan blindness itself (the auditor's double-pay),
    not the absence of the publish machinery — which P3/P6/P7 pin."""
    import json

    set_monitor_state("payout_account", NEW.lower())
    set_monitor_state("payout_account_history", json.dumps([OLD.lower(), NEW.lower()]))


class TestFailoverScan:
    def test_p1_failover_payout_from_old_account_is_adopted(self, monitor):
        """The auditor's exact matrix row: old account paid after the
        backup; failover host scans with its own account configured. The
        sealed payout must be found through the account history and the
        deposit adopted — never paid a second time."""
        _plant_post_boot_state()
        scan = _scan_by_sender({OLD: [_chain_tx(7, sender=OLD, deposit_ref=DEP)], NEW: []})
        build, post = _drive_first_sight(monitor, scan_fake=scan)
        assert post.call_count == 0, "SECOND PAYOUT BROADCAST from the failover account — the auditor's row verbatim"
        dep = get_deposit(DEP)
        assert dep is not None and dep["status"] == BridgeDepositStatus.COMPLETED.value, (
            f"row must adopt the chain truth through the old account's history, got {dep and dep['status']}"
        )

    def test_p2_same_account_control_still_adopts(self, monitor):
        """The auditor's control row: same account before and after — the
        pre-existing single-account adoption must keep working through the
        union scan unchanged."""
        scan = _scan_by_sender({NEW: [_chain_tx(7, sender=NEW, deposit_ref=DEP)]})
        build, post = _drive_first_sight(monitor, scan_fake=scan)
        assert post.call_count == 0, "control broken: same-account adoption no longer works"
        dep = get_deposit(DEP)
        assert dep is not None and dep["status"] == BridgeDepositStatus.COMPLETED.value

    def test_p3_bootstrap_seeds_history_from_legacy_key(self, monitor):
        """The linchpin unit: a pre-upgrade restored ledger carries only
        the legacy ``payout_account`` key. The boot publish must seed the
        history from it BEFORE overwriting the key, or the evidence dies
        at first boot and every scan after is blind to the old account."""
        _plant_restored_legacy_state()
        _publish(monitor)
        import json

        history = json.loads(get_monitor_state("payout_account_history") or "[]")
        assert OLD.lower() in history, f"old account lost at boot — restore blindness: {history}"
        assert NEW.lower() in history, f"configured account missing from history: {history}"

    def test_p4_old_account_scan_failure_fails_closed(self, monitor):
        """Union fail-closed: the old account's scan errors while the new
        one's is clean. The missing slice may hide the proof — construction
        must NOT proceed (a partial answer is a guess)."""
        _plant_post_boot_state()
        scan = _scan_by_sender({NEW: []}, fail_senders=(OLD,))
        build, post = _drive_first_sight(monitor, scan_fake=scan)
        assert post.call_count == 0, "payout executed with part of the account union unscanned — fail-open"
        dep = get_deposit(DEP)
        assert dep is None or dep["status"] != BridgeDepositStatus.SUBMITTED.value, "construction proceeded on a partial scan"

    def test_p5_unrelated_old_account_payout_does_not_block(self, monitor):
        """No over-match: the old account's history has payouts — none
        carrying this deposit's reference — construction proceeds. The
        union widens the search, not the match criteria."""
        _plant_post_boot_state()
        scan = _scan_by_sender({OLD: [_chain_tx(7, sender=OLD, deposit_ref="0xother" + "0" * 52)], NEW: []})
        build, post = _drive_first_sight(monitor, scan_fake=scan)
        dep = get_deposit(DEP)
        assert dep is not None and dep["status"] == BridgeDepositStatus.SUBMITTED.value, (
            f"legitimate payment blocked by an unrelated old-account payout: {dep and dep['status']}"
        )

    def test_p6_history_append_is_idempotent(self, monitor):
        """Restarts must not grow the history: publishing twice with the
        same configured account leaves exactly one entry for it."""
        import json

        _plant_restored_legacy_state()
        _publish(monitor)
        _publish(monitor)
        history = json.loads(get_monitor_state("payout_account_history") or "[]")
        assert sorted(history) == sorted({OLD.lower(), NEW.lower()}), (
            f"history grew or lost entries across restarts: {history}"
        )

    def test_p7_case_variants_do_not_duplicate(self, monitor):
        """Addresses arrive case-mangled across config styles (EIP-55 vs
        lowercase). The history must dedupe case-insensitively or the scan
        cost doubles per rotation for nothing."""
        import json

        set_monitor_state("payout_account", "0x" + "E" * 40)  # same account as OLD, uppercased
        _publish(monitor)
        history = json.loads(get_monitor_state("payout_account_history") or "[]")
        assert len([a for a in history if a.lower() == OLD.lower()]) == 1, (
            f"case-variant duplication in the history: {history}"
        )

    def test_p8_sealed_evidence_outweighs_unsealed_across_accounts(self, monitor):
        """Union priority: a sealed payment in the old account and an
        unsealed reference-carrying tx in the new one — the sealed proof
        of payment must win (paid > in_flight), exactly as within one
        account's scan."""
        _plant_post_boot_state()
        scan = _scan_by_sender(
            {
                OLD: [_chain_tx(7, sender=OLD, deposit_ref=DEP)],
                NEW: [_chain_tx(8, sender=NEW, deposit_ref=DEP, sealed=False)],
            }
        )
        build, post = _drive_first_sight(monitor, scan_fake=scan)
        assert post.call_count == 0
        dep = get_deposit(DEP)
        assert dep is not None and dep["status"] == BridgeDepositStatus.COMPLETED.value, (
            f"sealed cross-account proof lost to an unsealed row: {dep and dep['status']}"
        )

    def test_p9_unreadable_scan_state_fails_closed(self, monitor):
        """The scan-account union lives in the ledger state. When that
        state cannot be read — corrupted history JSON is the deterministic
        harness shape — falling back to the configured account alone is
        exactly the single-account blindness this fix exists to close:
        the probe must go inconclusive and construction must NOT proceed."""
        set_monitor_state("payout_account_history", "{not json")
        scan = _scan_by_sender({NEW: []})
        build, post = _drive_first_sight(monitor, scan_fake=scan)
        assert post.call_count == 0, "construction proceeded with the scan-account union unreadable"
        dep = get_deposit(DEP)
        assert dep is None or dep["status"] != BridgeDepositStatus.SUBMITTED.value
