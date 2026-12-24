"""Hermetic pins for #5108 — a dropped payment replays its dead hash for 7 days.

AUDIT-OPSSIGN-REPLAY-DEAD-HASH-1: the signer stores the tx hash at pool
admission. If the payment is dropped later, an identical request is answered
``ok/replay`` with the dead hash — presented as paid while nothing was — and
the lost payment is missing from the operator's open-sends list.

Fix under test: the replay answer annotates the chain-proven sealed state so
a dead hash is never presented as paid, and the operator reconcile tool gains
a read-only check listing stored hashes that never sealed.
"""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest

from aitbc_ops_signer.config import Config
from aitbc_ops_signer.ledger import DailyLedger
from aitbc_ops_signer.server import OpsSignerServer, request

PAYEE = "0xEB29516824E95AdFFeEdfc914941F0fbEd0bB1a4"
OPS_PEER = (1234, 1001, 4242)


class ProbingSigner:
    """Sign spy with a scriptable chain probe."""

    def __init__(self, statuses: dict[str, str | None] | None = None) -> None:
        self.calls: list[tuple[str, int]] = []
        self.probes: list[str] = []
        self._statuses = statuses if statuses is not None else {}

    def sign_and_send(self, *, to: str, amount_units: int) -> str:
        self.calls.append((to, amount_units))
        return "0x" + "ab" * 32

    def tx_chain_status(self, tx_hash: str) -> str | None:
        self.probes.append(tx_hash)
        return self._statuses.get(tx_hash)


def _cfg(tmp_path: Path, **over) -> Config:
    allow = tmp_path / "ops-signer.allow"
    allow.write_text(f"{PAYEE}\n")
    base = {
        "socket_path": str(tmp_path / "ops.sock"),
        "allow_file": str(allow),
        "ledger_path": str(tmp_path / "ledger.db"),
        "audit_path": str(tmp_path / "audit.log"),
        "wallet_path": str(tmp_path / "ops.json"),
        "max_per_tx": 1_000,
        "max_per_day": 2_500,
    }
    base.update(over)
    return Config(**base)


def _wait_sock(path: Path, timeout: float = 5.0) -> None:
    for _ in range(100):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.connect(str(path))
            return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"socket never served: {path}")


@pytest.fixture
def running(tmp_path):
    """Serve with a ProbingSigner; yields (server, signer, sock_path)."""
    cfg = _cfg(tmp_path)
    srv = OpsSignerServer(cfg, creds_fn=lambda _c: OPS_PEER, group_gid_fn=lambda _n: 4242)
    signer = ProbingSigner()
    srv.signer = signer  # replace the real Signer; ledger stays real
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    _wait_sock(Path(cfg.socket_path))
    yield srv, signer, cfg.socket_path
    srv.stop()
    t.join(timeout=5)


def _pay(sock_path: str, memo: str = "S-10", amount: int = 100) -> dict:
    return request(sock_path, {"op": "sign_payment", "to": PAYEE, "amount_units": amount, "memo": memo})


class TestReplaySealedAnnotation:
    def test_replay_of_sealed_hash_annotates_sealed_true(self, running, tmp_path):
        """CONTROL-path for the new contract: a hash the chain proves sealed
        annotates sealed=true — the honest presentation of a real payment."""
        srv, signer, sock = running
        first = _pay(sock)
        assert first["result"] == "signed"
        signer._statuses[first["tx_hash"]] = "sealed"
        second = _pay(sock)
        assert second["result"] == "replay"
        assert second.get("sealed") is True, second

    def test_replay_of_dropped_hash_is_not_presented_as_paid(self, running):
        """The audit core: the hash is nowhere on-chain — the replay must not
        present the payment as paid."""
        srv, signer, sock = running
        first = _pay(sock)
        signer._statuses[first["tx_hash"]] = "absent"
        second = _pay(sock)
        assert second["result"] == "replay"
        assert second.get("sealed") is not True, f"a dead hash must never present as paid: {second}"
        assert second.get("sealed") is False, second

    def test_replay_pending_hash_is_not_sealed(self, running):
        """A hash still in the pool is not sealed yet — the annotation must
        not leap ahead of the chain."""
        srv, signer, sock = running
        first = _pay(sock)
        signer._statuses[first["tx_hash"]] = "pending"
        second = _pay(sock)
        assert second.get("sealed") is False, second

    def test_probe_failure_never_presents_sealed(self, running):
        """CONTROL (fail-closed): when the chain cannot be read the answer
        admits the unknown — it must never assert sealed."""
        srv, signer, sock = running
        first = _pay(sock)
        signer._statuses[first["tx_hash"]] = None  # probe inconclusive
        second = _pay(sock)
        assert second["result"] == "replay"
        assert second.get("sealed") is not True, second


class TestOperatorDeadHashCheck:
    def _ledger_with_rows(self, tmp_path: Path) -> DailyLedger:
        ledger = DailyLedger(tmp_path / "ledger.db")
        # row 1: hashed, old — the dead payment
        row1 = ledger.admit(100, memo="dead", to_addr=PAYEE, max_per_day=2500)
        ledger.record_tx_hash(row1, "0x" + "dd" * 32)
        # row 2: hashed, old — genuinely sealed
        row2 = ledger.admit(100, memo="sealed", to_addr=PAYEE, max_per_day=2500)
        ledger.record_tx_hash(row2, "0x" + "ee" * 32)
        # age both rows beyond the check horizon
        conn = ledger._connect()
        conn.execute("UPDATE spends SET ts = ?", (time.time() - 3 * 86400,))
        return ledger

    def test_check_lists_the_unsealed_hashed_row(self, tmp_path):
        """The audit's operator surface: a stored hash that never sealed is
        visible — the lost payment is no longer missing from the open list."""
        ledger = self._ledger_with_rows(tmp_path)
        from aitbc_ops_signer.reconcile import unsealed_hashed_rows

        probe = lambda h: "absent" if h == "0x" + "dd" * 32 else "sealed"  # noqa: E731
        rows = unsealed_hashed_rows(ledger, probe, min_age_seconds=86400)
        hashes = [r["tx_hash"] for r in rows]
        assert "0x" + "dd" * 32 in hashes, rows

    def test_check_omits_sealed_rows(self, tmp_path):
        """CONTROL: a genuinely sealed payment is not operator noise."""
        ledger = self._ledger_with_rows(tmp_path)
        from aitbc_ops_signer.reconcile import unsealed_hashed_rows

        probe = lambda h: "absent" if h == "0x" + "dd" * 32 else "sealed"  # noqa: E731
        rows = unsealed_hashed_rows(ledger, probe, min_age_seconds=86400)
        hashes = [r["tx_hash"] for r in rows]
        assert "0x" + "ee" * 32 not in hashes, rows

    def test_check_omits_rows_younger_than_the_horizon(self, tmp_path):
        """CONTROL: a fresh hash is legitimately in flight — the age filter
        keeps the listing signal-only."""
        ledger = DailyLedger(tmp_path / "ledger.db")
        row1 = ledger.admit(100, memo="fresh", to_addr=PAYEE, max_per_day=2500)
        ledger.record_tx_hash(row1, "0x" + "ff" * 32)
        from aitbc_ops_signer.reconcile import unsealed_hashed_rows

        rows = unsealed_hashed_rows(ledger, lambda h: "absent", min_age_seconds=86400)
        assert rows == [], rows
