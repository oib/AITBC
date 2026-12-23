"""#5094 AUDIT-BM-ABANDON-WRONG-ACCOUNT-1 — the slot proof must read the
envelope's own account.

The defect: `abandon_payout` reads the nonce and the transaction history
of the CONFIGURED payout account, not of the account in the envelope's
own `from`. After a payout-account change, the old envelope is judged
dead by looking at the wrong account — "safe to re-sign" — and the old
payment can still land: 5 AIT from the new account AND 5 AIT from the
old one. The auditor tested it end-to-end; the sweep does it by itself.

The direction (auditor): use the envelope's `from` for the nonce read and
the transaction query; when it differs from the configured account, never
re-sign AUTOMATICALLY — the manual operator path stays, because a held
row needs a resolution and the operator's attestation is deliberate.
"""

import json
import os
import sys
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

OLD = "0x" + "b" * 40  # the account the envelope was signed from
NEW = "0x" + "c" * 40  # the configured account after rotation
RECIPIENT = "0x" + "d" * 40
DEP = "0xdep5094" + "0" * 55


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", NEW)  # the ROTATED configured account
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    monkeypatch.setenv("AITBC_CHAIN_ID", "bc-test")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    m._db_path = db_path
    return m


def _envelope(sender=OLD, nonce=0):
    return {
        "type": "TRANSFER",
        "chain_id": "bc-test",
        "from": sender,
        "to": RECIPIENT,
        "amount": 500,
        "nonce": nonce,
        "fee": 360000,
        "payload": {"amount": 500},
    }


def _plant_row(envelope):
    create_deposit(DEP, "0xfrom", "0.01", RECIPIENT)
    update_deposit(
        DEP,
        ait_amount="5",
        status=BridgeDepositStatus.SUBMITTED,
        signed_tx=json.dumps(envelope),
        envelope_hash="0xenvhash",
        ait_tx_hash="0xenvhash",
    )


def _chain_tx(sender, nonce, tx_id, *, recipient=RECIPIENT, amount=500, status="confirmed"):
    return {
        "transaction_id": tx_id,
        "tx_hash": f"0xchain{tx_id:058x}",
        "nonce": nonce,
        "block_height": 1000 + tx_id,
        "status": status,
        "type": "TRANSFER",
        "sender": sender,
        "recipient": recipient,
        "value": amount,
        "fee": 360000,
        "payload": {"amount": amount},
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


def _scan_mock(scan_map, calls):
    """scan_map: sender-address -> rows to serve. Records every query's sender."""

    def fake_get(url, params=None, timeout=None, **kw):
        if "rpc/transactions" in str(url):
            sender = str((params or {}).get("sender") or "")
            calls.append(sender)
            return _Resp(scan_map.get(sender, []))
        if "rpc/transaction/" in str(url):
            return _Resp({}, status_code=404)  # hash probes: nothing sealed
        return _Resp([], status_code=404)

    return fake_get


def _drive_abandon(monitor, envelope, *, nonces, scan_map, automatic=False):
    """nonces: address -> chain nonce the account read returns. Returns the
    abandon verdict plus the scan-sender calls observed."""
    calls: list[str] = []
    _plant_row(envelope)

    def nonce_for(address):
        return nonces.get(str(address).lower(), nonces.get(address))

    with (
        patch.object(monitor, "_account_nonce", side_effect=nonce_for),
        patch.object(monitor, "_head_height", return_value=2000),
        patch("httpx.Client.get", side_effect=_scan_mock(scan_map, calls)),
    ):
        if automatic:
            result = monitor.abandon_payout(DEP, automatic=True)
        else:
            result = monitor.abandon_payout(DEP)
    return result, calls


class TestWrongAccountProof:
    def test_p1_mismatch_nonce_passed_on_new_account_still_refuses(self, monitor):
        """The auditor's defect verbatim: envelope nonce 0 signed from the
        OLD account, configured NEW account at nonce 3 — pre-fix reads the
        NEW account's nonce (3 > 0) and the NEW account's history, judges
        the slot consumed by another payment, re-signs; the old envelope
        still lands. Post-fix the nonce read must hit the OLD account —
        still at 0 — and refuse outright."""
        result, calls = _drive_abandon(
            monitor,
            _envelope(sender=OLD, nonce=0),
            nonces={OLD.lower(): 0, NEW.lower(): 3, OLD: 0, NEW: 3},
            scan_map={NEW: [_chain_tx(NEW, 0, 700, recipient="0x" + "e" * 40)]},
        )
        abandoned, why = result
        assert not abandoned, f"ABANDONED ON THE WRONG ACCOUNT'S PROOF — the double-pay defect verbatim: {why}"
        dep = get_deposit(DEP)
        assert dep["status"] == BridgeDepositStatus.SUBMITTED.value, "the row must stay SUBMITTED"

    def test_p2_same_account_genuine_abandon_still_works(self, monitor):
        """Both-ways control: same account (no rotation — configured IS the
        envelope sender), nonce genuinely passed, slot occupied by a
        different confirmed tx — abandonment must still proceed, or stuck
        rows can never recover."""
        env = _envelope(sender=NEW, nonce=0)
        result, calls = _drive_abandon(
            monitor,
            env,
            nonces={NEW.lower(): 3, NEW: 3},
            scan_map={NEW: [_chain_tx(NEW, 0, 700, recipient="0x" + "e" * 40)]},
        )
        abandoned, why = result
        assert abandoned, f"a genuine same-account abandon must survive: {why}"

    def test_p3_envelope_sealed_on_old_account_refuses(self, monitor):
        """The money-critical direction: the envelope DID seal on the old
        account (the ledger just doesn't know — rotation timing). The scan
        of the envelope's own account finds it at its nonce slot — verdict
        'ours' — and abandonment refuses because the deposit will complete
        normally. Pre-fix the scan of the NEW account finds nothing of the
        kind and the payout is re-sent."""
        env = _envelope(sender=OLD, nonce=0)
        # the old account's chain history: our envelope sits at nonce 0,
        # plus later txs pushing the account nonce to 3
        old_rows = [
            _chain_tx(OLD, 0, 700),  # OUR envelope, sealed — content matches
            _chain_tx(OLD, 1, 701, recipient="0x" + "e" * 40),
            _chain_tx(OLD, 2, 702, recipient="0x" + "e" * 40),
        ]
        result, calls = _drive_abandon(
            monitor,
            env,
            nonces={OLD.lower(): 3, NEW.lower(): 5, OLD: 3, NEW: 5},
            scan_map={OLD: old_rows, NEW: []},
        )
        abandoned, why = result
        assert not abandoned, f"abandoned although the envelope is sealed on its own account: {why}"
        assert not any(c.lower() == NEW.lower() for c in calls if c), (
            "the scan queried the CONFIGURED account — the wrong-account defect shape"
        )

    def test_p4_proven_dead_mismatch_holds_for_operator_not_auto(self, monitor):
        """Even when the correct proof holds — the old account's nonce
        genuinely passed the envelope nonce with a different tx in the slot —
        a changed payout account means the sweep must NOT re-sign
        automatically: operator territory (rotation may be mid-flight,
        deliberate, or hostile). The manual path stays open — a held row
        needs a resolution and the operator's attestation is deliberate."""
        env = _envelope(sender=OLD, nonce=0)
        scan = {OLD: [_chain_tx(OLD, 0, 700, recipient="0x" + "e" * 40)]}  # different tx holds the slot
        # NEW sits at nonce 0 (a fresh rotation): the correct nonce read —
        # the OLD account's 3 — is load-bearing for the manual half; reading
        # the configured account would refuse even here.
        nonces = {OLD.lower(): 3, NEW.lower(): 0, OLD: 3, NEW: 0}
        # automatic: drive the real sweep path — the sweep marks its call
        # automatic, and a rotated account must hold even with the proof
        # holding; a pin calling abandon_payout directly would not bind the
        # sweep's flag at all
        _plant_row(env)
        calls2: list[str] = []

        def nonce_for2(address):
            return nonces.get(str(address).lower(), nonces.get(address))

        with (
            patch.object(monitor, "_account_nonce", side_effect=nonce_for2),
            patch.object(monitor, "_head_height", return_value=2000),
            patch("httpx.Client.get", side_effect=_scan_mock(scan, calls2)),
        ):
            monitor._triage_submitted_deposit(get_deposit(DEP), 2000)
        dep = get_deposit(DEP)
        assert dep["status"] == BridgeDepositStatus.SUBMITTED.value, (
            f"the sweep re-signed on a rotated account — row moved to {dep['status']}"
        )
        assert dep.get("signed_tx"), "the envelope was cleared — the sweep abandoned despite the mismatch"
        # manual operator path: the proof holds, so abandonment proceeds
        dep_row = monitor and get_deposit(DEP)
        if dep_row:  # fresh row for the manual pass
            update_deposit(DEP, status=BridgeDepositStatus.SUBMITTED)
        result2, _ = _drive_abandon(monitor, env, nonces=nonces, scan_map=scan, automatic=False)
        abandoned_manual, why_manual = result2
        assert abandoned_manual, f"the deliberate operator path must stay open: {why_manual}"

    def test_p5_envelope_without_from_fails_closed(self, monitor):
        """A malformed envelope carrying no sender cannot be proven against
        ANY account — refuse, never guess."""
        env = _envelope(sender=OLD, nonce=0)
        del env["from"]
        result, calls = _drive_abandon(
            monitor,
            env,
            nonces={OLD.lower(): 3, NEW.lower(): 3, OLD: 3, NEW: 3},
            # abandonment-friendly scan: a different tx holds the slot on the
            # configured account — without the guard nothing else would refuse
            scan_map={NEW: [_chain_tx(NEW, 0, 700, recipient="0x" + "e" * 40)]},
        )
        abandoned, why = result
        assert not abandoned, "abandoned on an envelope with no sender — fail-open"
