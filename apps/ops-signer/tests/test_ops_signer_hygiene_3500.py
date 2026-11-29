"""#3500 pins — ops-signer hygiene.

- ``dry_run`` runs the same (memo, to, amount) dedupe as the real path:
  a completed identical payment answers ``dry_run_replay`` with the
  recorded hash, an unresolved identical send answers ``send_in_flight``
  instead of a misleading ``dry_run_pass``.
- ``sign_and_send`` validates the node-returned tx hash shape
  (``0x`` + 64 hex) before it can reach the ledger row or the audit
  line — a malformed hash is an ambiguous outcome, never a clean send.
- The ``request`` client helper bounds the reply it reads.
- Docs and the config default agree on the DATA-LAYOUT ledger path.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path

import pytest

from aitbc_ops_signer.config import Config
from aitbc_ops_signer.ledger import DailyLedger
from aitbc_ops_signer.server import handle_request, request
from aitbc_ops_signer.signer import Signer

import aitbc_ops_signer.signer as signer_mod
from aitbc.exceptions import AmbiguousRequestError

PAYEE = "0xEB29516824E95AdFFeEdfc914941F0fbEd0bB1a4"
OPS_PEER = (1234, 1001, 4242)
VALID_HASH = "0x" + "ab" * 32


class SpySigner:
    def __init__(self, ret: str | None = None) -> None:
        self.calls: list[tuple[str, int]] = []
        self.ret = ret or ("0x" + os.urandom(32).hex())

    def sign_and_send(self, *, to: str, amount_units: int) -> str:
        self.calls.append((to, amount_units))
        return self.ret


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    allow = tmp_path / "ops-signer.allow"
    allow.write_text(f"{PAYEE}\n")
    return Config(
        allow_file=str(allow),
        ledger_path=str(tmp_path / "ledger.db"),
        audit_path=str(tmp_path / "audit.log"),
        wallet_path=str(tmp_path / "ops.json"),
        max_per_tx=1_000,
        max_per_day=2_500,
    )


@pytest.fixture
def deps(cfg: Config):
    return {
        "config": cfg,
        "ledger": DailyLedger(cfg.ledger_path),
        "signer": SpySigner(),
        "peer": OPS_PEER,
        "peer_gid": OPS_PEER[2],
    }


def req(**kw) -> dict:
    base = {"op": "sign_payment", "to": PAYEE, "amount_units": 500, "memo": "S-10"}
    base.update(kw)
    return base


# --- dry_run runs dedupe -------------------------------------------------------


def test_dry_run_fresh_payment_passes_and_writes_nothing(deps):
    r = handle_request(req(dry_run=True), **deps)
    assert r == {"ok": True, "result": "dry_run_pass"}
    assert deps["signer"].calls == []
    assert deps["ledger"].spent_last_24h() == 0
    assert deps["ledger"].unreconciled() == []


def test_dry_run_replays_a_completed_identical_payment(deps):
    first = handle_request(req(), **deps)
    assert first["result"] == "signed"
    calls_before = len(deps["signer"].calls)

    r = handle_request(req(dry_run=True), **deps)
    assert r == {"ok": True, "result": "dry_run_replay", "tx_hash": first["tx_hash"]}
    # No second send, no second ledger row.
    assert len(deps["signer"].calls) == calls_before
    assert deps["ledger"].spent_last_24h() == 500


def test_dry_run_reports_in_flight_for_unresolved_identical_send(deps):
    # Admit a row whose send outcome was never recorded (hashless).
    row_id = deps["ledger"].admit_or_find(500, memo="S-10", to_addr=PAYEE.lower(), max_per_day=2_500)[1]
    assert row_id is not None

    r = handle_request(req(dry_run=True), **deps)
    assert r == {"ok": False, "result": "refused", "reason": "send_in_flight"}
    assert deps["signer"].calls == []


def test_dry_run_still_enforces_day_cap(deps):
    deps["ledger"].admit(2_400, memo="K-4", to_addr=PAYEE.lower(), max_per_day=2_500)
    r = handle_request(req(amount_units=500, dry_run=True), **deps)
    assert r["ok"] is False and r["reason"] == "over_day_cap"


def test_dry_run_dedupe_is_scoped_to_memo_to_amount(deps):
    handle_request(req(), **deps)  # signs S-10/500
    # Different memo, same amount/to: a fresh payment, still a pass.
    assert handle_request(req(memo="S-11", dry_run=True), **deps)["result"] == "dry_run_pass"
    # Same memo, different amount: also fresh.
    assert handle_request(req(amount_units=400, dry_run=True), **deps)["result"] == "dry_run_pass"


def test_lookup_duplicate_ignores_pruned_aged_hash(deps):
    ledger = deps["ledger"]
    row_id = ledger.admit_or_find(500, memo="S-10", to_addr=PAYEE.lower(), max_per_day=2_500)[1]
    ledger.record_tx_hash(row_id, VALID_HASH)
    # Age the row past retention: the real admit path would have pruned it.
    ledger._connect().execute("UPDATE spends SET ts=? WHERE id=?", (time.time() - 8 * 86_400, row_id))
    kind, _ = ledger.lookup_duplicate(memo="S-10", to_addr=PAYEE.lower(), amount_units=500)
    assert kind == "none"
    # A hashless row of any age still counts (never auto-pruned).
    ledger._connect().execute("UPDATE spends SET tx_hash=NULL WHERE id=?", (row_id,))
    kind, _ = ledger.lookup_duplicate(memo="S-10", to_addr=PAYEE.lower(), amount_units=500)
    assert kind == "in_flight"


# --- node-returned tx hash is validated ----------------------------------------


class _FakeHTTP:
    def __init__(self, post_result: dict) -> None:
        self.post_result = post_result
        self.posts: list[dict] = []

    def get(self, path: str):
        if path == "/health":
            return {"supported_chains": ["test-chain"]}
        if path.startswith("/rpc/account/"):
            return {"nonce": 7}
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path: str, json: dict | None = None):
        assert path == "/rpc/transaction"
        self.posts.append(json or {})
        return self.post_result


def _real_signer(cfg: Config, http: _FakeHTTP, monkeypatch: pytest.MonkeyPatch) -> Signer:
    monkeypatch.setattr(signer_mod, "_credential_password", lambda _p: "pw")
    monkeypatch.setattr(signer_mod, "_load_wallet", lambda _p, _pw: {"address": "0x" + "11" * 20})
    monkeypatch.setattr(signer_mod, "_private_key", lambda _w: object())
    monkeypatch.setattr(signer_mod, "sign_transaction", lambda tx, _k: tx)
    return Signer(cfg, http_factory=lambda: http)


def test_sign_and_send_returns_valid_hash(cfg, monkeypatch):
    http = _FakeHTTP({"transaction_hash": VALID_HASH})
    signer = _real_signer(cfg, http, monkeypatch)
    assert signer.sign_and_send(to=PAYEE, amount_units=500) == VALID_HASH


@pytest.mark.parametrize(
    "bad_hash",
    [
        "0x" + "zz" * 32,  # non-hex
        "0x" + "ab" * 31,  # short
        VALID_HASH + "\n0xforged",  # line break smuggles a second audit record
        "not-a-hash",
        "",
    ],
)
def test_sign_and_send_rejects_malformed_node_hash(cfg, monkeypatch, bad_hash):
    http = _FakeHTTP({"transaction_hash": bad_hash})
    signer = _real_signer(cfg, http, monkeypatch)
    with pytest.raises(AmbiguousRequestError):
        signer.sign_and_send(to=PAYEE, amount_units=500)


def test_sign_and_send_missing_hash_is_ambiguous(cfg, monkeypatch):
    http = _FakeHTTP({})
    signer = _real_signer(cfg, http, monkeypatch)
    with pytest.raises(AmbiguousRequestError):
        signer.sign_and_send(to=PAYEE, amount_units=500)


def test_malformed_hash_keeps_cap_reservation_and_skips_ledger_hash(deps):
    """End-to-end: an ambiguous send holds the cap row hashless — the
    dedupe then blocks an identical retry instead of double-paying."""
    deps["signer"] = SpySigner()  # unused; replaced below
    deps["signer"] = _AmbiguousSigner()
    r = handle_request(req(), **deps)
    assert r == {"ok": False, "result": "ambiguous", "reason": "send_outcome_unknown"}
    rows = deps["ledger"].unreconciled()
    assert len(rows) == 1 and rows[0]["memo"] == "S-10"
    # Identical retry is refused in-flight, not re-sent.
    r2 = handle_request(req(), **deps)
    assert r2["reason"] == "send_in_flight"


class _AmbiguousSigner:
    def sign_and_send(self, *, to: str, amount_units: int) -> str:
        raise AmbiguousRequestError("submission returned a malformed transaction_hash")


# --- client helper bounds the reply --------------------------------------------


def _flood_server(sock_path: str, payload: bytes, stop: threading.Event) -> None:
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(1)
    srv.settimeout(0.2)
    try:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            with conn:
                conn.settimeout(2)
                try:
                    conn.recv(65536)
                except OSError:
                    pass
                try:
                    conn.sendall(payload)
                except OSError:
                    pass  # client aborted after exceeding its read bound
    finally:
        srv.close()


def test_request_bounds_reply_size(tmp_path):
    sock_path = str(tmp_path / "flood.sock")
    stop = threading.Event()
    t = threading.Thread(target=_flood_server, args=(sock_path, b"x" * 200_000, stop), daemon=True)
    t.start()
    try:
        for _ in range(100):
            if Path(sock_path).exists():
                break
            time.sleep(0.05)
        with pytest.raises(ValueError, match="exceeded"):
            request(sock_path, {"op": "sign_payment"}, max_reply_bytes=1024)
    finally:
        stop.set()
        t.join(timeout=5)


def test_request_still_parses_a_normal_reply(tmp_path):
    sock_path = str(tmp_path / "ok.sock")
    reply = json.dumps({"ok": True, "result": "dry_run_pass"}).encode() + b"\n"
    stop = threading.Event()
    t = threading.Thread(target=_flood_server, args=(sock_path, reply, stop), daemon=True)
    t.start()
    try:
        for _ in range(100):
            if Path(sock_path).exists():
                break
            time.sleep(0.05)
        assert request(sock_path, {"op": "sign_payment"}) == {"ok": True, "result": "dry_run_pass"}
    finally:
        stop.set()
        t.join(timeout=5)


# --- docs agree on the ledger path ----------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[3]
# #3496 moved signer state into a root-only StateDirectory outside the
# aitbc-writable /var/lib/aitbc tree.
_LIVE_LEDGER = "/var/lib/aitbc-ops-signer/ledger.db"
_LIVE_AUDIT = "/var/lib/aitbc-ops-signer/audit.log"
# Env assignments must not point at the pre-#3496 locations (bare paths
# still appear in the runbook's mv migration comments — that is fine).
_STALE_ENV = (
    "OPS_LEDGER_PATH=/var/lib/aitbc/ops-signer/ledger.db",
    "OPS_LEDGER_PATH=/var/lib/aitbc/ops-signer-ledger.db",
    "OPS_LEDGER_PATH=/var/lib/aitbc/data/ops-signer-ledger.db",
    "OPS_AUDIT_LOG=/var/lib/aitbc/ops-signer/audit.log",
    "OPS_AUDIT_LOG=/var/lib/aitbc/ops-signer-audit.log",
)


def test_config_default_matches_live_ledger_path():
    assert Config().ledger_path == _LIVE_LEDGER
    assert Config().audit_path == _LIVE_AUDIT


def test_runbook_and_checklist_name_the_live_ledger_path():
    for rel in (
        "docs/ops/ops-signer-runbook.md",
        "docs/ops/ops-signer-install-checklist.md",
    ):
        text = (_REPO_ROOT / rel).read_text()
        assert f"OPS_LEDGER_PATH={_LIVE_LEDGER}" in text, rel
        assert f"OPS_AUDIT_LOG={_LIVE_AUDIT}" in text, rel
        for stale in _STALE_ENV:
            assert stale not in text, (rel, stale)
