"""#3085 (AUDIT-ATTEST-EXIT-1): quote retention binds to escrow expiry.

The executor's ``quotes`` map is volatile: ``_QUOTE_TTL_SECONDS`` (flat 1h)
used to prune every quote on ``quoted_at`` alone, so an honest
accept→execute→attest cycle longer than an hour lost the attestation and
the result payload needed for ``/complete`` — the release was then
structurally unpayable even though the buyer had sealed its attestation
on-chain. Retention now binds to the escrow's own ``expires_at`` (+ grace):
a quote that reached the escrow gate carries ``escrow_expires_at`` and
survives until the funding window closes, not for a fixed hour.
"""

import time

import agent_task_executor as ate
import pytest

PROVIDER = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
BUYER = "buyer-node0"

PRICE_TABLE = {"whisper": {"service_type": "whisper", "model": "base", "price": "0.02"}}


def _quote(**over):
    q = {
        "buyer": BUYER,
        "price": "0.02",
        "offer_id": "whisper-base",
        "offer_model": "base",
        "request": {"task_id": "t-1", "service_type": "whisper", "payload_ref": "QmP"},
        "quoted_at": time.time() - 7200,  # 2h old — past the flat TTL
    }
    q.update(over)
    return q


class TestQuoteAgeBindsToEscrowExpiry:
    def test_escrow_bound_quote_survives_flat_ttl(self):
        """A quote carrying escrow_expires_at in the future is retained past
        the flat 1h TTL — the attestation window is the escrow's window."""
        entry = _quote(escrow_expires_at=time.time() + 1800)
        assert ate._quote_age_ok(entry, time.time()) is True

    def test_escrow_bound_quote_dies_after_expiry_plus_grace(self):
        # Past expiry AND past the 900s grace → pruned.
        entry = _quote(escrow_expires_at=time.time() - 2000)
        assert ate._quote_age_ok(entry, time.time()) is False

    def test_escrow_bound_quote_survives_grace(self):
        """Just past expiry the quote lives on through the grace so a late
        attestation/release can still land."""
        entry = _quote(escrow_expires_at=time.time() - 100)
        # expires_at -100s ago, grace default 900 → still retained.
        assert ate._quote_age_ok(entry, time.time()) is True

    def test_unbound_quote_keeps_flat_ttl(self):
        """No escrow binding → the original 1h TTL still applies."""
        entry = _quote()
        assert ate._quote_age_ok(entry, time.time()) is False

    def test_fresh_quote_always_ok(self):
        entry = _quote(quoted_at=time.time())
        assert ate._quote_age_ok(entry, time.time()) is True

    def test_prune_keeps_escrow_bound_drops_unbound(self):
        quotes = {
            "t-bound": _quote(task_id="t-bound", escrow_expires_at=time.time() + 600),
            "t-free": _quote(task_id="t-free"),
        }
        live = ate._prune_quotes(quotes)
        assert "t-bound" in live
        assert "t-free" not in live


class TestEscrowExpiryStamp:
    """The escrow's expires_at is recorded on the quote at execution time."""

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        for var in ("AGENT_SIGNING_KEY", "AGENT_EXECUTOR_SIGNING_KEY", "MINER_WALLET_ADDRESS"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("MINER_WALLET_KEY_FILE", "/nonexistent/test-wallet.json")

    def test_run_accepted_task_stamps_escrow_expires_at(self, monkeypatch):
        monkeypatch.setattr(ate, "_fetch_task_payload", lambda *a, **k: b"{}")
        monkeypatch.setattr(ate, "_ipfs_add", lambda *a, **k: "QmResult")
        monkeypatch.setattr(
            ate,
            "SERVICE_HANDLERS",
            {**ate.SERVICE_HANDLERS, "whisper": lambda req, payload: b'{"ok": true}'},
        )
        sent = []
        monkeypatch.setattr(
            ate,
            "_send_message",
            lambda *a, **k: sent.append(a) or True,
        )
        state = {"quotes": {}, "done": []}
        expires_at = time.time() + 7200
        escrow = {
            "task_id": "t-stamp",
            "escrow_status": "locked",
            "agent": PROVIDER,
            "amount": 72_000_000,
            "tx_hash_lock": "0xlock",
            "lock_sealed": True,
            "expires_at": expires_at,
        }
        quote = {
            "buyer": BUYER,
            "price": "0.02",
            "offer_id": "whisper-base",
            "offer_model": "base",
            "request": {"task_id": "t-stamp", "service_type": "whisper", "payload_ref": "QmP"},
            "quoted_at": time.time(),
        }

        outcome = ate._run_accepted_task("t-stamp", BUYER, "aitbc-miner-1", PROVIDER, quote, state, escrow)

        assert outcome == "executed"
        assert quote["escrow_expires_at"] == expires_at
        # On-chain escrow → release deferred until buyer attests (#3080);
        # the quote must survive past the flat TTL for that window (#3085).
        assert quote.get("needs_attestation") is True
        assert quote["result"]["result_ref"] == "QmResult"
        aged = dict(quote, quoted_at=time.time() - 7200)
        assert ate._quote_age_ok(aged, time.time()) is True
