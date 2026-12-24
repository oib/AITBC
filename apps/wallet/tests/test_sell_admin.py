"""sell_admin CLI tests (ETH-13) — every verb, refusal path, audit columns."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from aitbc.security.encryption import encrypt_value
from aitbc.utils import ait_to_units
from wallet_app.bridge import sell_admin as admin
from test_sell_escrow_monitor import _eth_rpc_stub
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge import sell_escrow_settlement as ses
from wallet_app.bridge.bridge_db import (
    get_sell_eth_committed_since,
    get_sell_lock_by_ait_tx_hash,
    get_sell_pending_eth_reserve,
    init_db,
    insert_sell_lock,
    insert_sell_quote,
    update_sell_lock_status,
)

TEST_ESCROW_KEY = "0x" + "22" * 32
_ESCROW_PASSWORD = "test-escrow-pass"
TEST_TREASURY = "0x3333333333333333333333333333333333333333"
SHOP_AIT = "0x4444444444444444444444444444444444444444"
SHOP_ETH = "0x5555555555555555555555555555555555555555"
LOCK_HASH = "0x" + "ab" * 32
SEALED_HASH = "0x" + "77" * 32
_SIG = "de" * 65


def _escrow_address() -> str:
    from eth_keys import keys as eth_keys

    return eth_keys.PrivateKey(bytes.fromhex("22" * 32)).public_key.to_checksum_address()


def _escrow_scan_page_stub(state):
    """#5019: page-level scan stub driving the REAL scan machinery — the scan
    itself feeds the durable scan inbox exactly as in production, so tests
    exercise the cursor + inbox path rather than a replaced scan."""

    async def _transfers_page(address: str, *, limit: int, before_id: int | None = None) -> list[dict]:
        txs = state.setdefault("transfers", [])
        for pos, t in enumerate(txs):
            t.setdefault("transaction_id", pos + 1)
        rows = [t for t in txs if before_id is None or t["transaction_id"] < before_id]
        return sorted(rows, key=lambda t: -t["transaction_id"])[:limit]

    return _transfers_page


@pytest.fixture
def admin_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """sell_admin environment: tmp DB + empty env file (keeps real
    /etc/aitbc files out), sell config env vars set, chain seams stubbed."""
    db_path = tmp_path / "bridge.db"
    escrow = _escrow_address()
    wallet_file = tmp_path / "escrow.json"
    wallet_file.write_text(json.dumps({"address": escrow, "private_key": encrypt_value(TEST_ESCROW_KEY, _ESCROW_PASSWORD)}))
    wallet_file.chmod(0o600)
    # The fixture simulates a root-run admin (geteuid -> 0 below), which
    # would make the #3358 owner check demand a root-owned file — tmp files
    # are user-owned. The check itself is pinned in
    # test_sell_escrow_key_slot_3358.py; sweep-now tests are about sweep
    # logic, not slot hygiene.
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
    }

    async def _account_view(address: str) -> tuple[int, Decimal]:
        return int(state["escrow_nonce"]), Decimal(str(state["escrow_balance"]))

    async def _transfers(address: str, limit: int = 0) -> list[dict]:
        return list(state["transfers"])

    async def _no_escrow_below(address: str, before_id: int) -> list[dict]:
        return []

    async def _broadcast(tx: dict) -> str:
        state["ait_sends"].append(tx)
        return "0x" + "ff" * 32

    async def _fetch_tx(tx_hash: str) -> dict | None:
        # #2889 canonical recheck: default = chain agrees with the ledger
        # row; state["canonical_txs"] overrides per-test (None = reorged out).
        canon = state.setdefault("canonical_txs", {})
        if tx_hash in canon:
            return canon[tx_hash]
        row = get_sell_lock_by_ait_tx_hash(tx_hash)
        if row is None:
            # #2891: non-lock hashes (escrow sweep outflows) default to a
            # canonically sealed tx — the depth-0 view and canonical agree
            # unless the test overrides via canonical_txs.
            return {
                "tx_hash": tx_hash,
                "status": "confirmed",
                "block_height": 1,
                "block_hash": None,
            }
        return {
            "tx_hash": tx_hash,
            "status": "confirmed",
            "block_height": row.get("locked_height") or 1,
            "block_hash": row.get("lock_block_hash"),
        }

    async def _height() -> int:
        return int(state.get("chain_height", 1000))

    # #5197: the refund path now scans the ETH chain before signing — the
    # admin harness needs a chain view. The blocks-capable stub's default
    # (unscripted heights exist, empty, densely timestamped) IS the clean
    # chain every refund-scan pin here expects.
    monkeypatch.setattr(
        wdm,
        "_eth_rpc",
        _eth_rpc_stub(receipts=state.setdefault("receipts", {}), nonces={"latest": 0, "pending": 0}),
    )
    monkeypatch.setattr(sellmon, "_account_view", _account_view)

    monkeypatch.setattr(sellmon, "_fetch_transfers_page", _escrow_scan_page_stub(state))
    monkeypatch.setattr(sellmon, "_fetch_escrow_below", _no_escrow_below)
    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _fetch_tx)
    monkeypatch.setattr(sellmon, "_broadcast_ait_tx", _broadcast)
    monkeypatch.setattr(sellmon, "_chain_height", _height)
    monkeypatch.setattr(sellmon, "_db_initialized", False)
    # #3347: revive's canonical recheck shares the repeated-absence
    # counter — a verdict earned in one test must not leak into the next.
    ses._inbound_absent_counts.clear()

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        state["escrow"] = escrow
        state["db_path"] = db_path
        state["env_file"] = env_file
        yield state


def _run(state: dict, argv: list[str]) -> int:
    return admin.main(["--env-file", str(state["env_file"]), "--db", str(state["db_path"]), *argv])


def _insert_quote(ait_amount: Decimal = Decimal("10")) -> str:
    fee_ait = (ait_amount * Decimal("0.005")).quantize(Decimal("0.000001"))
    net_ait = ait_amount - fee_ait
    eth_amount = (net_ait * Decimal("0.28") / Decimal("3000")).quantize(Decimal("0.00000001"))
    return insert_sell_quote(
        shop_ait_address=SHOP_AIT,
        shop_eth_address=SHOP_ETH,
        ait_amount=ait_amount,
        rate_eth_usd=Decimal("3000"),
        ait_usd=Decimal("0.28"),
        fee_ait=fee_ait,
        eth_amount=eth_amount,
        expires_at=(datetime.now(UTC) + timedelta(seconds=900)).isoformat(),
    )


def _intent_blob(ait_tx_hash: str, *, lane: str = "settle", nonce: int = 5, ait: Decimal = Decimal("10")) -> str:
    """A persisted sweep intent as _escrow_sweep writes it (blob shape only)."""
    to = TEST_TREASURY if lane == "settle" else SHOP_AIT
    reason = "sell_settle" if lane == "settle" else "release never reached the chain"
    return json.dumps(
        {
            "type": "TRANSFER",
            "chain_id": "ait-testnet",
            "from": _escrow_address(),
            "to": to,
            "amount": ait_to_units(ait),
            "fee": ait_to_units(Decimal("0.01")),
            "nonce": nonce,
            "payload": {"amount": ait_to_units(ait), "sell_ref": ait_tx_hash, "reason": reason},
            "signature": _SIG,
        }
    )


def _seed_lock(
    status: str,
    *,
    tx: str = LOCK_HASH,
    ait: Decimal = Decimal("10"),
    eth: Decimal | None = None,
    nonce: int | None = None,
    blob: str | None = None,
    with_quote: bool = False,
    error: str | None = None,
) -> str:
    quote_id = _insert_quote(ait) if with_quote else None
    insert_sell_lock(
        ait_tx_hash=tx,
        shop_ait_address=SHOP_AIT,
        shop_eth_address=SHOP_ETH,
        amount_ait=ait,
        eth_amount=eth,
        quote_id=quote_id,
        status=status,
        locked_height=900,
        error=error,
    )
    extras: dict[str, Any] = {}
    if nonce is not None:
        extras["escrow_out_nonce"] = nonce
    if blob is not None:
        extras["escrow_out_tx"] = blob
    if extras:
        update_sell_lock_status(tx, status, **extras)
    return tx


def _sealed_sweep_tx(
    sell_ref: str,
    to: str,
    ait: Decimal,
    nonce: int,
    tx_hash: str = SEALED_HASH,
) -> dict:
    """A sealed escrow outbound TRANSFER — the shape _find_escrow_outflow matches."""
    return {
        "tx_hash": tx_hash,
        "sender": _escrow_address(),
        "recipient": to,
        "value": ait_to_units(ait),
        "payload": {"amount": ait_to_units(ait), "sell_ref": sell_ref, "reason": "x"},
        "block_height": 950,
        "nonce": nonce,
        "status": "confirmed",
        "type": "TRANSFER",
    }


def _sweep_review_lock(lane: str = "settle", nonce: int = 5, **kw: Any) -> str:
    """A needs_review_sweep row holding a persisted settle/refund intent.

    The settle-lane seed carries the ETH-leg facts every real mid-settle
    row has: the machine writes eth_tx_hash/release_nonce at release,
    strictly before any settle intent can exist — a settle-intent row
    without them is an inconsistent shape no honest path produces, and
    #5198's resweep refusal treats it as such."""
    tx = kw.pop("tx", LOCK_HASH)
    if lane == "settle":
        kw.setdefault("eth", Decimal("0.001"))
    seeded = _seed_lock(
        "needs_review_sweep",
        tx=tx,
        nonce=nonce,
        blob=_intent_blob(tx, lane=lane, nonce=nonce),
        error="escrow nonce 5 consumed by an unmatched transaction",
        **kw,
    )
    if lane == "settle":
        update_sell_lock_status(
            tx,
            "needs_review_sweep",
            eth_tx_hash="0x" + "ed" * 32,
            release_nonce=nonce,
        )
    return seeded


class TestHostGates:
    """Root-on-hub-only + ledger-presence refusals (decided 14 Oct)."""

    def test_refuse_non_root(self, admin_env, monkeypatch, capsys):
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
        assert _run(admin_env, ["list"]) == 2
        assert "as root" in capsys.readouterr().out

    def test_refuse_non_hub(self, admin_env, monkeypatch, capsys):
        monkeypatch.setenv("BLOCKCHAIN_MODE", "follower")
        assert _run(admin_env, ["list"]) == 2
        assert "hub" in capsys.readouterr().out

    def test_refuse_missing_default_db(self, admin_env, monkeypatch, capsys, tmp_path):
        """Without the ledger the command refuses — it must not let
        init_db create an empty DB on a host that never had one."""
        missing = tmp_path / "absent" / "bridge.db"
        # #3337: main() re-resolves DB_PATH from the env set — the missing
        # ledger must come through BRIDGE_DEPOSITS_DB, not a patched attr.
        monkeypatch.setenv("BRIDGE_DEPOSITS_DB", str(missing))
        rc = admin.main(["--env-file", str(admin_env["env_file"]), "list"])
        assert rc == 2
        assert "ledger" in capsys.readouterr().out
        assert not missing.exists()

    def test_refuse_missing_db_arg(self, admin_env, capsys, tmp_path):
        rc = _run(admin_env, ["--db", str(tmp_path / "gone.db"), "list"])
        assert rc == 2
        assert "ledger" in capsys.readouterr().out


class TestStatus:
    """CLI-5: `status` prints sell_config_status + non-secret config — the
    sell lane's state readable without journald (env-only verb)."""

    def test_disabled_state(self, admin_env, capsys):
        rc = _run(admin_env, ["status"])
        assert rc == 0
        doc = json.loads(capsys.readouterr().out)
        assert doc["enabled"] is False
        assert doc["reason"] == "sell escrow disabled"
        assert doc["flags"]["sell_escrow_enabled"] is False
        # Config parses independently of the feature flag — addresses and
        # limits still show so the operator can see what enabling would use.
        assert doc["config"]["escrow_address"]
        assert doc["config"]["chain_id"] == "ait-testnet"
        assert doc["config"]["escrow_wallet_configured"] is True
        # No key-slot path or credential name leaks into the doc.
        assert str(admin_env["db_path"]) not in json.dumps(doc)
        for secret_key in ("escrow_wallet_path", "escrow_credential_file", "escrow_credential_name", "private_key"):
            assert secret_key not in doc["config"]

    def test_enabled_state(self, admin_env, capsys, monkeypatch):
        monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
        monkeypatch.setenv("BRIDGE_ENABLED", "true")
        rc = _run(admin_env, ["status"])
        assert rc == 0
        doc = json.loads(capsys.readouterr().out)
        assert doc["enabled"] is True
        assert doc["reason"] == ""
        assert doc["feature_enabled"] is True

    def test_bridge_off_reports_reason(self, admin_env, capsys, monkeypatch):
        monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
        rc = _run(admin_env, ["status"])
        assert rc == 0
        doc = json.loads(capsys.readouterr().out)
        assert doc["enabled"] is False
        assert doc["reason"] == "bridge disabled"

    def test_status_runs_without_ledger(self, admin_env, capsys, tmp_path, monkeypatch):
        """The env-only verb bypasses the ledger gate — status must still
        answer when the DB does not exist."""
        missing = tmp_path / "no-such-dir" / "bridge.db"
        rc = admin.main(["--env-file", str(admin_env["env_file"]), "--db", str(missing), "status"])
        assert rc == 0
        assert "enabled" in capsys.readouterr().out

    def test_status_still_gated(self, admin_env, capsys, monkeypatch):
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
        rc = _run(admin_env, ["status"])
        assert rc == 2
        assert "root" in capsys.readouterr().out


class TestList:
    def test_lists_open_rows(self, admin_env):
        _seed_lock("locked", tx=LOCK_HASH)
        _seed_lock("settled", tx="0x" + "cd" * 32)
        rc = _run(admin_env, ["list"])
        assert rc == 0

    def test_open_filter_hides_terminal(self, admin_env, capsys):
        _seed_lock("locked", tx=LOCK_HASH)
        _seed_lock("settled", tx="0x" + "cd" * 32)
        _run(admin_env, ["list"])
        out = capsys.readouterr().out
        assert LOCK_HASH in out
        assert "cd" * 32 not in out
        assert "1 row(s)" in out

    def test_status_filter(self, admin_env, capsys):
        _sweep_review_lock()
        _run(admin_env, ["list", "--status", "needs_review_sweep"])
        assert LOCK_HASH in capsys.readouterr().out

    def test_status_filter_no_match(self, admin_env, capsys):
        _seed_lock("locked", tx=LOCK_HASH)
        rc = _run(admin_env, ["list", "--status", "needs_review_sweep"])
        assert rc == 0
        assert "no sell locks match" in capsys.readouterr().out


class TestInspect:
    def test_unknown_hash(self, admin_env, capsys):
        assert _run(admin_env, ["inspect", "0xdead"]) == 1
        assert "no sell lock" in capsys.readouterr().out

    def test_full_view_without_blob(self, admin_env, capsys):
        _sweep_review_lock(with_quote=True)
        assert _run(admin_env, ["inspect", LOCK_HASH]) == 0
        out = capsys.readouterr().out
        assert "needs_review_sweep" in out
        assert "escrow_out_nonce: 5" in out
        assert "sell_ref" in out  # parsed intent payload
        assert "sweep lane: settle" in out
        assert "nonce=0" in out and "balance=1000" in out  # escrow chain view
        # The signed blob and its signature must never print.
        assert _SIG not in out
        assert '"signature"' not in out.replace("<present>", "")

    def test_quote_shown(self, admin_env, capsys):
        _sweep_review_lock(with_quote=True)
        _run(admin_env, ["inspect", LOCK_HASH])
        out = capsys.readouterr().out
        assert "quote:" in out and "rate_eth_usd" in out


class TestConfirmSwept:
    def test_dry_run_writes_nothing(self, admin_env, capsys):
        _sweep_review_lock()
        admin_env["transfers"] = [_sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 5)]
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH])
        assert rc == 0
        assert "dry-run" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_confirm_settles_with_audit(self, admin_env, capsys):
        _sweep_review_lock()
        admin_env["transfers"] = [_sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 5)]
        rc = _run(
            admin_env,
            ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH, "--confirm", "--note", "manual check", "--operator", "opsbot"],
        )
        assert rc == 0
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "settled"
        assert row["settle_tx_hash"] == SEALED_HASH
        assert row["resolved_by"] == "opsbot"
        assert row["resolved_at"]
        assert row["operator_note"] == "manual check"
        assert "operator:confirm-swept" in row["error"]
        assert row["settled_at"]

    def test_confirm_refund_lane(self, admin_env):
        _sweep_review_lock(lane="refund")
        admin_env["transfers"] = [_sealed_sweep_tx(LOCK_HASH, SHOP_AIT, Decimal("10"), 5)]
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH, "--confirm", "--note", "refund sealed"])
        assert rc == 0
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "refunded"
        assert row["refund_tx_hash"] == SEALED_HASH

    def test_missing_blob_lane_from_outflow(self, admin_env):
        """Blob gone but nonce recorded — the sealed outflow's recipient decides the lane."""
        _seed_lock("needs_review_sweep", nonce=5, blob=None)
        admin_env["transfers"] = [_sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 5)]
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH, "--confirm", "--note", "n"])
        assert rc == 0
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "settled"

    def test_refuse_wrong_status(self, admin_env, capsys):
        _seed_lock("released")
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "not operator-gated" in capsys.readouterr().out

    def test_needs_review_not_matched(self, admin_env, capsys):
        """Plain needs_review (release path) is machine-owned — never operator-resolved here."""
        _seed_lock("needs_review")
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review"

    def test_refuse_hash_mismatch(self, admin_env, capsys):
        """The sealed outflow exists but the supplied --tx names a different hash."""
        _sweep_review_lock()
        admin_env["transfers"] = [_sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 5)]
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", "0x" + "99" * 32, "--confirm", "--note", "n"])
        assert rc == 1
        assert "does not equal" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_refuse_shallow_canonical_outflow(self, admin_env, capsys):
        """#3345/#2891: the match ran on the depth-0 view — a canonical tx
        confirmed but not yet buried SELL_SEAL_DEPTH blocks refuses; the
        terminal write waits for the same gate the monitor applies."""
        _sweep_review_lock()
        admin_env["transfers"] = [_sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 5)]
        admin_env["canonical_txs"] = {
            SEALED_HASH: {
                "tx_hash": SEALED_HASH,
                "status": "confirmed",
                "block_height": 999,  # head 1000 - 999 = 1 < SELL_SEAL_DEPTH 3
                "block_hash": None,
            }
        }
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "not canonically sealed yet" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_refuse_reorged_outflow(self, admin_env, capsys):
        """#3345: canonical chain no longer seals the matched outflow —
        the depth-0 hit was a phantom; refuse, never write terminal."""
        _sweep_review_lock()
        admin_env["transfers"] = [_sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 5)]
        admin_env["canonical_txs"] = {SEALED_HASH: None}  # reorged out
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "not provably sealed" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_refuse_already_settled(self, admin_env, capsys):
        """Double-sweep guard: a settled row is terminal — confirm-swept
        must refuse it even with a valid-looking hash."""
        _seed_lock("settled")
        admin_env["transfers"] = [_sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 5)]
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "not operator-gated" in capsys.readouterr().out

    def test_refuse_foreign_nonce_outflow(self, admin_env, capsys):
        """An outflow sealed at a nonce this row never recorded — another
        row's sweep — can never be credited here."""
        _sweep_review_lock(nonce=5)
        foreign = _sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 6, tx_hash=SEALED_HASH)
        admin_env["transfers"] = [foreign]
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "no sealed escrow outflow" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_refuse_sell_ref_mismatch(self, admin_env, capsys):
        """Same nonce+recipient+amount but a different sell_ref — hard refuse."""
        _sweep_review_lock()
        foreign = _sealed_sweep_tx("0x" + "ef" * 32, TEST_TREASURY, Decimal("10"), 5, tx_hash=SEALED_HASH)
        admin_env["transfers"] = [foreign]
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "no sealed escrow outflow" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_refuse_no_nonce(self, admin_env, capsys):
        _seed_lock("needs_review_sweep", blob=_intent_blob(LOCK_HASH))
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH])
        assert rc == 1
        assert "no recorded sweep nonce" in capsys.readouterr().out

    def test_confirm_requires_note(self, admin_env, capsys):
        _sweep_review_lock()
        admin_env["transfers"] = [_sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 5)]
        rc = _run(admin_env, ["confirm-swept", LOCK_HASH, "--tx", SEALED_HASH, "--confirm"])
        assert rc == 2
        assert "requires --note" in capsys.readouterr().out

    def test_tx_flag_required(self, admin_env):
        _sweep_review_lock()
        with pytest.raises(SystemExit):
            _run(admin_env, ["confirm-swept", LOCK_HASH])


class TestRequeue:
    def test_dry_run(self, admin_env, capsys):
        _sweep_review_lock()
        rc = _run(admin_env, ["requeue", LOCK_HASH])
        assert rc == 0
        assert "status=settling" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_settle_lane_requeues_to_settling(self, admin_env):
        """#3344: the row returns to the IN-FLIGHT status so the monitor's
        resolver re-drives the stored nonce+blob — never a fresh sweep."""
        _sweep_review_lock()
        rc = _run(admin_env, ["requeue", LOCK_HASH, "--confirm", "--note", "foreign tx was a funding top-up"])
        assert rc == 0
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "settling"
        assert row["resolved_by"]
        assert row["operator_note"] == "foreign tx was a funding top-up"
        assert "operator:requeue" in row["error"]
        # Requeue grants a fresh bounded re-broadcast budget for the blob.
        assert row["sweep_rebroadcasts"] == 0

    def test_refund_lane_requeues_to_refunding(self, admin_env):
        _sweep_review_lock(lane="refund")
        rc = _run(admin_env, ["requeue", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 0
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "refunding"

    def test_refuse_while_sweep_in_flight(self, admin_env, capsys):
        _sweep_review_lock()
        _seed_lock("settling", tx="0x" + "cd" * 32, nonce=6, blob=_intent_blob("0x" + "cd" * 32, nonce=6))
        rc = _run(admin_env, ["requeue", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "already in flight" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_refuse_unreadable_intent(self, admin_env, capsys):
        """Blob missing entirely — the lane cannot be derived; refuse."""
        _seed_lock("needs_review_sweep", nonce=5)
        rc = _run(admin_env, ["requeue", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "cannot tell which lane" in capsys.readouterr().out

    def test_refuse_needs_review(self, admin_env, capsys):
        _seed_lock("needs_review")
        rc = _run(admin_env, ["requeue", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "not operator-gated" in capsys.readouterr().out

    def test_requeued_row_redrives_stored_blob_same_nonce(self, admin_env, monkeypatch):
        """#3344: the requeued row is resolved by _resolve_escrow_sweep —
        the recorded nonce is still free, so the STORED signed blob is
        re-broadcast at the SAME nonce (chain-deduped: the old blob sealing
        late can never pay twice). A fresh _escrow_sweep at a new nonce —
        the pre-fix behavior — would double-pay."""
        _sweep_review_lock()  # settle lane, recorded nonce 5
        assert _run(admin_env, ["requeue", LOCK_HASH, "--confirm", "--note", "n"]) == 0
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "settling"

        async def _height() -> int:
            return 1000

        monkeypatch.setattr(sellmon, "_chain_height", _height)
        cfg = sellmon._sell_config()
        asyncio.run(sellmon._resolve_escrow_sweep(cfg, row))

        # The stored blob went out verbatim — same nonce, same signature.
        assert len(admin_env["ait_sends"]) == 1
        sent = admin_env["ait_sends"][0]
        assert sent["nonce"] == 5
        assert sent["signature"] == _SIG
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "settling"
        assert row["escrow_out_nonce"] == 5

        # The old blob sealing late resolves the row — exactly one payment.
        admin_env["transfers"] = [_sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 5, tx_hash=SEALED_HASH)]
        asyncio.run(sellmon._resolve_escrow_sweep(cfg, get_sell_lock_by_ait_tx_hash(LOCK_HASH)))
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "settled"
        assert row["settle_tx_hash"] == SEALED_HASH
        assert len(admin_env["ait_sends"]) == 1

    def test_requeued_row_bounces_back_on_foreign_nonce(self, admin_env):
        """#3344 fail-closed leg: if the recorded nonce was consumed by a
        foreign tx the resolver returns the row to needs_review_sweep —
        requeue never produces a blind second sweep."""
        _sweep_review_lock()
        assert _run(admin_env, ["requeue", LOCK_HASH, "--confirm", "--note", "n"]) == 0
        admin_env["escrow_nonce"] = 6  # nonce 5 consumed by something else

        cfg = sellmon._sell_config()
        asyncio.run(sellmon._resolve_escrow_sweep(cfg, get_sell_lock_by_ait_tx_hash(LOCK_HASH)))
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "needs_review_sweep"
        assert "consumed by an unmatched" in (row["error"] or "")
        assert not admin_env["ait_sends"]


class TestResweep:
    """#3346: the exit for needs_review_sweep rows whose recorded intent is
    dead — missing nonce/blob, or a nonce a foreign tx consumed. resweep
    proves absence on-chain first, then returns the row to a fresh sweep."""

    def test_settle_lane_dead_nonce_resweeps_to_released(self, admin_env):
        """Blob+nonce recorded but the account nonce moved past it (foreign
        tx took the slot) and no sell_ref outflow exists — the intent is
        dead; the row gets a fresh settle sweep."""
        _sweep_review_lock()  # settle lane, recorded nonce 5
        admin_env["escrow_nonce"] = 6  # nonce 5 consumed by something else
        rc = _run(admin_env, ["resweep", LOCK_HASH, "--confirm", "--note", "foreign top-up took nonce 5"])
        assert rc == 0
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "released"
        assert row["error"] == "operator:resweep"
        assert row["sweep_rebroadcasts"] == 0
        assert row["operator_note"] == "foreign top-up took nonce 5"

    def test_missing_nonce_and_blob_needs_lane_flag(self, admin_env, capsys):
        """No recorded intent at all — the lane cannot be derived; the
        operator declares it."""
        _seed_lock("needs_review_sweep")
        rc = _run(admin_env, ["resweep", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "--lane" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

        rc = _run(admin_env, ["resweep", LOCK_HASH, "--lane", "refund", "--confirm", "--note", "n"])
        assert rc == 0
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "refund_pending"
        assert row["error"] == "operator:resweep"

    def test_refuse_when_sell_ref_outflow_exists(self, admin_env, capsys):
        """A sealed outflow already carries this lock's sell_ref — the
        intent may have landed; resweep must never double-pay."""
        _sweep_review_lock()
        admin_env["escrow_nonce"] = 6
        admin_env["transfers"] = [_sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 5)]
        rc = _run(admin_env, ["resweep", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "sell_ref" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_failed_sell_ref_outflow_does_not_block(self, admin_env):
        """A failed sweep moved no value — it cannot be the payment, so
        absence is still proven."""
        _sweep_review_lock()
        admin_env["escrow_nonce"] = 6
        failed = _sealed_sweep_tx(LOCK_HASH, TEST_TREASURY, Decimal("10"), 5, tx_hash="0x" + "99" * 32)
        failed["status"] = "failed"
        admin_env["transfers"] = [failed]
        rc = _run(admin_env, ["resweep", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 0
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "released"

    def test_refuse_when_recorded_nonce_still_free(self, admin_env, capsys):
        """Nonce unconsumed means the stored blob can still seal — resweep
        would double-pay; requeue is the exit."""
        _sweep_review_lock()  # nonce 5, account nonce still 0
        rc = _run(admin_env, ["resweep", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        out = capsys.readouterr().out
        assert "still unconsumed" in out
        assert "requeue" in out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_refuse_lane_conflict_with_blob(self, admin_env, capsys):
        _sweep_review_lock()  # settle-lane blob
        admin_env["escrow_nonce"] = 6
        rc = _run(admin_env, ["resweep", LOCK_HASH, "--lane", "refund", "--confirm", "--note", "n"])
        assert rc == 1
        assert "conflicts" in capsys.readouterr().out

    def test_dry_run_writes_nothing(self, admin_env, capsys):
        _sweep_review_lock()
        admin_env["escrow_nonce"] = 6
        rc = _run(admin_env, ["resweep", LOCK_HASH])
        assert rc == 0
        assert "dry-run" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_resweep_requires_note(self, admin_env):
        _sweep_review_lock()
        admin_env["escrow_nonce"] = 6
        rc = _run(admin_env, ["resweep", LOCK_HASH, "--confirm"])
        assert rc == 2


class TestWriteOff:
    def test_dry_run(self, admin_env, capsys):
        _seed_lock("locked")
        rc = _run(admin_env, ["write-off", LOCK_HASH, "--reason", "dead quote"])
        assert rc == 0
        assert "dry-run" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "locked"

    def test_confirm_writes_terminal(self, admin_env):
        _seed_lock("locked")
        rc = _run(
            admin_env,
            ["write-off", LOCK_HASH, "--reason", "dead quote", "--confirm", "--note", "op decision", "--operator", "opsbot"],
        )
        assert rc == 0
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "written_off"
        assert "operator:write-off dead quote" in row["error"]
        assert row["resolved_by"] == "opsbot"
        assert row["operator_note"] == "op decision"

    def test_reason_required(self, admin_env):
        _seed_lock("locked")
        with pytest.raises(SystemExit):
            _run(admin_env, ["write-off", LOCK_HASH, "--confirm", "--note", "n"])

    def test_refuse_terminal_row(self, admin_env, capsys):
        _seed_lock("settled")
        rc = _run(admin_env, ["write-off", LOCK_HASH, "--reason", "r", "--confirm", "--note", "n"])
        assert rc == 1
        assert "already terminal" in capsys.readouterr().out

    def test_refuse_inflight_send(self, admin_env, capsys):
        """A 'settling' row's blob may still seal — abandoning it strands truth."""
        _seed_lock("settling", nonce=5, blob=_intent_blob(LOCK_HASH))
        rc = _run(admin_env, ["write-off", LOCK_HASH, "--reason", "r", "--confirm", "--note", "n"])
        assert rc == 1
        assert "past the release decision" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "settling"

    @pytest.mark.parametrize(
        "status",
        [
            "released",  # ETH leg already left — AIT settle still owed
            "queued_fee_settle",  # same, sweep parked on fee float
            "refund_pending",  # AIT refund owed to the seller
            "queued_fee_refund",
            "orphaned",  # refund-bound
            "needs_review",  # ETH outcome ambiguous
            "needs_review_sweep",  # sweep outcome ambiguous — may double-pay
            "releasing",
            "refunding",
        ],
    )
    def test_refuse_post_release_statuses(self, admin_env, capsys, status):
        """#2923: write-off must not terminally abandon a row whose ETH leg
        already left or whose AIT leg is still owed — no guard meant a
        single command could strand money outside every worklist."""
        _seed_lock(status, nonce=5, blob=_intent_blob(LOCK_HASH))
        rc = _run(admin_env, ["write-off", LOCK_HASH, "--reason", "r", "--confirm", "--note", "n"])
        assert rc == 1
        assert "past the release decision" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == status

    @pytest.mark.parametrize("status", ["locked", "stale_price", "queued_reserve"])
    def test_allow_prerelease_statuses(self, admin_env, status):
        """Pre-release rows — nothing sent, nothing owed — stay write-off-able."""
        _seed_lock(status)
        rc = _run(
            admin_env,
            ["write-off", LOCK_HASH, "--reason", "dead quote", "--confirm", "--note", "n"],
        )
        assert rc == 0
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "written_off"


class TestSweepNow:
    def test_refuse_non_queued(self, admin_env, capsys):
        _sweep_review_lock()
        rc = _run(admin_env, ["sweep-now", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "only accelerates" in capsys.readouterr().out

    def test_refuse_inflight(self, admin_env, capsys):
        _seed_lock("queued_fee_settle", tx=LOCK_HASH)
        _seed_lock("settling", tx="0x" + "cd" * 32, nonce=6, blob=_intent_blob("0x" + "cd" * 32, nonce=6))
        rc = _run(admin_env, ["sweep-now", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "already in flight" in capsys.readouterr().out
        assert admin_env["ait_sends"] == []

    def test_dry_run(self, admin_env, capsys):
        _seed_lock("queued_fee_settle", tx=LOCK_HASH)
        rc = _run(admin_env, ["sweep-now", LOCK_HASH])
        assert rc == 0
        out = capsys.readouterr().out
        assert "planned sweep" in out and "sufficient" in out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "queued_fee_settle"
        assert admin_env["ait_sends"] == []

    def test_confirm_sends_through_monitor_path(self, admin_env, capsys):
        _seed_lock("queued_fee_settle", tx=LOCK_HASH)
        rc = _run(admin_env, ["sweep-now", LOCK_HASH, "--confirm", "--note", "funded the escrow"])
        assert rc == 0
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "settling"
        assert row["escrow_out_nonce"] == 0
        assert row["escrow_out_tx"]  # intent persisted before broadcast
        assert len(admin_env["ait_sends"]) == 1
        assert admin_env["ait_sends"][0]["payload"]["sell_ref"] == LOCK_HASH
        assert admin_env["ait_sends"][0]["to"] == TEST_TREASURY
        # The audit pre-write stamped the operator action.
        assert row["operator_note"] == "funded the escrow"
        assert row["resolved_by"]

    def test_confirm_refund_lane(self, admin_env):
        _seed_lock("queued_fee_refund", tx=LOCK_HASH, error="refund; escrow fee float deficit 5 AIT")
        rc = _run(admin_env, ["sweep-now", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 0
        assert admin_env["ait_sends"][0]["to"] == SHOP_AIT
        assert admin_env["ait_sends"][0]["payload"]["reason"] == "refund"
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "refunding"

    def test_short_float_reparks(self, admin_env, capsys):
        _seed_lock("queued_fee_settle", tx=LOCK_HASH)
        admin_env["escrow_balance"] = Decimal("1")  # amount 10 + 0.01 fee > 1
        rc = _run(admin_env, ["sweep-now", LOCK_HASH, "--confirm", "--note", "n"])
        assert rc == 1
        assert "re-parked" in capsys.readouterr().out
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "queued_fee_settle"
        assert "escrow fee float deficit" in row["error"]
        assert admin_env["ait_sends"] == []

    def test_confirm_requires_note(self, admin_env, capsys):
        _seed_lock("queued_fee_settle", tx=LOCK_HASH)
        rc = _run(admin_env, ["sweep-now", LOCK_HASH, "--confirm"])
        assert rc == 2
        assert "requires --note" in capsys.readouterr().out


class TestRevive:
    """#3347: 'reorged'/'below_fee' are machine-terminal — no worklist
    revisits them, so their escrowed AIT (or an already-released ETH leg)
    had no owner. revive is the only exit: it re-proves the inbound lock
    canonically sealed, then returns the row to the monitor status the
    operator picks — the monitor's own gates decide what happens next."""

    def test_dry_run(self, admin_env, capsys):
        _seed_lock("reorged")
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "refund_pending"])
        assert rc == 0
        assert "dry-run" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "reorged"

    def test_confirm_redrives_with_audit(self, admin_env):
        _seed_lock("reorged")
        rc = _run(
            admin_env,
            ["revive", LOCK_HASH, "--to", "released", "--confirm", "--note", "lock re-sealed", "--operator", "opsbot"],
        )
        assert rc == 0
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "released"
        assert row["resolved_by"] == "opsbot"
        assert row["operator_note"] == "lock re-sealed"
        assert "operator:revive" in row["error"]
        assert row["sweep_rebroadcasts"] == 0

    def test_below_fee_redrives(self, admin_env):
        _seed_lock("below_fee", error="orphan lock — 0.005 AIT at/below the 0.01 AIT refund sweep fee")
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "refund_pending", "--confirm", "--note", "n"])
        assert rc == 0
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "refund_pending"

    def test_refuse_while_lock_absent(self, admin_env, capsys):
        """A genuinely absent inbound lock has nothing to re-drive — revive
        refuses instead of re-arming a payout on a reorged-out AIT leg."""
        _seed_lock("reorged")
        admin_env["canonical_txs"] = {LOCK_HASH: None}
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "released", "--confirm", "--note", "n"])
        assert rc == 1
        assert "not canonically sealed" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "reorged"

    def test_refuse_wrong_status(self, admin_env, capsys):
        _seed_lock("locked")
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "released", "--confirm", "--note", "n"])
        assert rc == 1
        assert "revive only accepts" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "locked"

    def test_refuse_locked_after_eth_leg(self, admin_env, capsys):
        """--to locked re-runs the ETH release path — refused once the ETH
        leg already left (double-release guard); the settle/refund lanes
        stay available."""
        _seed_lock("reorged")
        update_sell_lock_status(LOCK_HASH, "reorged", eth_tx_hash="0x" + "ee" * 32)
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "locked", "--confirm", "--note", "n"])
        assert rc == 1
        assert "ETH leg already" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "reorged"
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "released", "--confirm", "--note", "n"])
        assert rc == 0
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "released"

    def test_refuse_inflight(self, admin_env, capsys):
        _seed_lock("reorged")
        _seed_lock("settling", tx="0x" + "cd" * 32, nonce=6, blob=_intent_blob("0x" + "cd" * 32, nonce=6))
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "released", "--confirm", "--note", "n"])
        assert rc == 1
        assert "already in flight" in capsys.readouterr().out
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "reorged"

    def test_confirm_requires_note(self, admin_env, capsys):
        _seed_lock("reorged")
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "released", "--confirm"])
        assert rc == 2
        assert "requires --note" in capsys.readouterr().out


# Pre-ETH-13 shape of bridge_sell_locks — a copy of the deployed schema
# without the audit columns, to prove init_db migrates it in place.
_OLD_LOCKS_DDL = """
    CREATE TABLE bridge_sell_locks (
        id TEXT PRIMARY KEY,
        quote_id TEXT,
        ait_tx_hash TEXT UNIQUE NOT NULL,
        shop_ait_address TEXT NOT NULL,
        shop_eth_address TEXT,
        amount_ait NUMERIC NOT NULL,
        eth_amount NUMERIC,
        requoted INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'locked',
        eth_tx_hash TEXT,
        release_nonce INTEGER,
        settle_tx_hash TEXT,
        refund_tx_hash TEXT,
        escrow_out_nonce INTEGER,
        escrow_out_tx TEXT,
        locked_height INTEGER,
        locked_at TIMESTAMP,
        error TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        released_at TIMESTAMP,
        settled_at TIMESTAMP,
        refunded_at TIMESTAMP
    )
"""


class TestAuditMigration:
    def test_init_db_adds_audit_columns_to_old_schema(self, tmp_path: Path):
        """A DB carrying the pre-ETH-13 schema gains the columns via init_db's
        ALTERs — the same mechanism retry_count/eth_withdrawal_release_attempts
        used."""
        import sqlite3

        db_path = tmp_path / "old.db"
        conn = sqlite3.connect(db_path)
        conn.execute(_OLD_LOCKS_DDL)
        conn.commit()
        conn.close()

        with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
            init_db()
            conn = sqlite3.connect(db_path)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(bridge_sell_locks)").fetchall()}
            conn.close()
            assert {"resolved_by", "resolved_at", "operator_note"} <= cols

            # …and rows migrate-through writes work on the upgraded schema.
            insert_sell_lock(
                ait_tx_hash=LOCK_HASH,
                shop_ait_address=SHOP_AIT,
                amount_ait=Decimal("10"),
                status="needs_review_sweep",
            )
            ok = update_sell_lock_status(
                LOCK_HASH,
                "written_off",
                error="operator:write-off test",
                resolved_by="opsbot",
                resolved_at="2026-10-14T12:00:00",
                operator_note="migrated row audit",
            )
            assert ok
            row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
            assert row["resolved_by"] == "opsbot"
            assert row["operator_note"] == "migrated row audit"


class TestCapAccounting:
    """The decided-14-Oct semantics: a written-off row counts toward the
    daily release cap only when it actually recorded a release tx, and is
    always out of the pending reserve."""

    def test_written_off_with_release_counts(self, admin_env):
        """Release broadcast before the write-off — the ETH may be gone,
        so the spend still counts (same as a settled row)."""
        _seed_lock("written_off", tx=LOCK_HASH, ait=Decimal("10"), eth=Decimal("0.005"))
        update_sell_lock_status(LOCK_HASH, "released", eth_tx_hash="0x" + "dd" * 32, release_nonce=3)
        update_sell_lock_status(LOCK_HASH, "written_off")
        since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        assert get_sell_eth_committed_since(since) > 0

    def test_written_off_without_release_excluded(self, admin_env):
        """Written off before any release — nothing left the wallet."""
        _seed_lock("written_off", tx=LOCK_HASH, ait=Decimal("10"), eth=Decimal("0.005"))
        since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        assert get_sell_eth_committed_since(since) == 0

    def test_written_off_out_of_reserve(self, admin_env):
        """The reserve is for ETH not yet paid — an abandoned row frees it."""
        _seed_lock("written_off", tx=LOCK_HASH, ait=Decimal("10"), eth=Decimal("0.005"))
        assert get_sell_pending_eth_reserve() == 0


class TestRefundTargetEthGuard5014:
    """#5014 AUDIT-WALLET-ADMIN-REFUND-AFTER-ETH-PAID-1: revive/resweep must
    refuse a refund target unless the recorded ETH release is proven never
    sent, and the refund sweep path itself re-checks before signing."""

    def _with_release(self, status: str, **kw) -> str:
        tx = _seed_lock(status, eth=Decimal("0.001"), **kw)
        update_sell_lock_status(tx, status, eth_tx_hash="0x" + "ee" * 32, release_nonce=3)
        return tx

    @staticmethod
    def _verify_as(monkeypatch, outcome: str):
        async def _verify(row):
            return outcome, "test"

        monkeypatch.setattr(ses, "_verify_sell_release_outcome", _verify)

    # --- revive --to refund_pending ---

    def test_revive_refund_refused_when_release_sent(self, admin_env, monkeypatch):
        self._verify_as(monkeypatch, "sent")
        self._with_release("reorged")
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "refund_pending", "--confirm", "--note", "n"])
        assert rc == 1
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "reorged"
        assert admin_env["ait_sends"] == []

    def test_revive_refund_refused_when_release_unknown(self, admin_env, monkeypatch):
        self._verify_as(monkeypatch, "unknown")
        self._with_release("reorged")
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "refund_pending", "--confirm", "--note", "n"])
        assert rc == 1
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "reorged"

    def test_revive_refund_accepted_when_release_proven_not_sent(self, admin_env, monkeypatch):
        self._verify_as(monkeypatch, "not_sent")
        self._with_release("reorged")
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "refund_pending", "--confirm", "--note", "n"])
        assert rc == 0
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "refund_pending"
        # And the monitor's own sweep then pays the shop — the honest refund.
        asyncio.run(sellmon._process_sell_lock(sellmon._sell_config(), get_sell_lock_by_ait_tx_hash(LOCK_HASH)))
        assert len(admin_env["ait_sends"]) == 1
        assert admin_env["ait_sends"][0]["to"].lower() == SHOP_AIT.lower()

    def test_revive_released_target_not_blocked_by_guard(self, admin_env, monkeypatch):
        """--to released is the correct resolution when the ETH was paid —
        the guard only protects the refund target."""
        self._verify_as(monkeypatch, "sent")
        self._with_release("reorged")
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "released", "--confirm", "--note", "n"])
        assert rc == 0
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "released"

    # --- resweep --lane refund ---

    def test_resweep_refund_refused_when_release_sent(self, admin_env, monkeypatch):
        self._verify_as(monkeypatch, "sent")
        tx = _sweep_review_lock(lane="refund")  # refund-lane blob, recorded nonce 5
        update_sell_lock_status(tx, "needs_review_sweep", eth_tx_hash="0x" + "ee" * 32, release_nonce=3)
        admin_env["escrow_nonce"] = 6  # nonce 5 dead — absence proof passes
        rc = _run(admin_env, ["resweep", LOCK_HASH, "--lane", "refund", "--confirm", "--note", "n"])
        assert rc == 1
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_resweep_refund_refused_when_release_unknown(self, admin_env, monkeypatch):
        self._verify_as(monkeypatch, "unknown")
        tx = _sweep_review_lock(lane="refund")
        update_sell_lock_status(tx, "needs_review_sweep", eth_tx_hash="0x" + "ee" * 32, release_nonce=3)
        admin_env["escrow_nonce"] = 6
        rc = _run(admin_env, ["resweep", LOCK_HASH, "--lane", "refund", "--confirm", "--note", "n"])
        assert rc == 1
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "needs_review_sweep"

    def test_resweep_refund_accepted_when_release_proven_not_sent(self, admin_env, monkeypatch):
        self._verify_as(monkeypatch, "not_sent")
        tx = _sweep_review_lock(lane="refund")
        update_sell_lock_status(tx, "needs_review_sweep", eth_tx_hash="0x" + "ee" * 32, release_nonce=3)
        admin_env["escrow_nonce"] = 6
        rc = _run(admin_env, ["resweep", LOCK_HASH, "--lane", "refund", "--confirm", "--note", "n"])
        assert rc == 0
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] == "refund_pending"

    # --- the runtime net in the refund path itself ---

    def test_refund_sweep_rechecks_release_sent(self, admin_env, monkeypatch):
        """A row already sitting in refund_pending (raced/legacy write)
        whose release proves sent must not pay the shop — the machine
        parks it back onto the release-verification lane instead."""
        self._verify_as(monkeypatch, "sent")
        self._with_release("refund_pending")
        asyncio.run(sellmon._process_sell_lock(sellmon._sell_config(), get_sell_lock_by_ait_tx_hash(LOCK_HASH)))
        assert admin_env["ait_sends"] == []
        row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
        assert row["status"] == "needs_review"

    def test_refund_sweep_rechecks_release_unknown(self, admin_env, monkeypatch):
        self._verify_as(monkeypatch, "unknown")
        self._with_release("refund_pending")
        asyncio.run(sellmon._process_sell_lock(sellmon._sell_config(), get_sell_lock_by_ait_tx_hash(LOCK_HASH)))
        assert admin_env["ait_sends"] == []
        assert get_sell_lock_by_ait_tx_hash(LOCK_HASH)["status"] != "refunding"

    def test_refund_sweep_proceeds_when_release_proven_not_sent(self, admin_env, monkeypatch):
        """Control: the honest refund still signs and broadcasts."""
        self._verify_as(monkeypatch, "not_sent")
        self._with_release("refund_pending")
        asyncio.run(sellmon._process_sell_lock(sellmon._sell_config(), get_sell_lock_by_ait_tx_hash(LOCK_HASH)))
        assert len(admin_env["ait_sends"]) == 1
        assert admin_env["ait_sends"][0]["to"].lower() == SHOP_AIT.lower()

    def test_refund_sweep_without_release_intent_unaffected(self, admin_env, monkeypatch):
        """Rows that never released ETH carry no intent, so the #5014
        re-check passes them for free and the refund paths keep working.

        #5197 inversion: absence of intent is NO LONGER proof by
        construction — post-restore the original timeline may have paid
        before the backup. The refund-time ETH scan decides instead: this
        row is seeded PRICED on the harness's clean chain, so the scan
        proves absence and the sweep proceeds. The unpriced hold shape is
        pinned in test_refund_after_eth_5197."""
        _seed_lock("refund_pending", eth=Decimal("0.00093"))
        asyncio.run(sellmon._process_sell_lock(sellmon._sell_config(), get_sell_lock_by_ait_tx_hash(LOCK_HASH)))
        assert len(admin_env["ait_sends"]) == 1

    # --- the corrected refusal text ---

    def test_locked_target_refusal_no_longer_offers_bare_refund(self, admin_env, capsys):
        """The old text offered '--to refund_pending (refund owed)' as a
        plain alternative — the refund is only valid when the release is
        proven never sent, and the text must say so."""
        _seed_lock("reorged")
        update_sell_lock_status(LOCK_HASH, "reorged", eth_tx_hash="0x" + "ee" * 32)
        rc = _run(admin_env, ["revive", LOCK_HASH, "--to", "locked", "--confirm", "--note", "n"])
        assert rc == 1
        out = capsys.readouterr().out
        assert "(refund owed)" not in out
        assert "proven" in out
