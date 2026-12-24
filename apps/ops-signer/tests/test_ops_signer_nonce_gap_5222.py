"""#5222 pins — the nonce counter must not ratchet past a hole forever.

After a payment that never seals, the remembered ``_next_nonce`` stays one
too high: every later payment is accepted and reported sent, yet none can
seal until the service restarts (the audit's measurement on node2). The
fix direction the audit sanctions: before signing, take the first free
number with the shared ``first_free_nonce`` (#5136) — the mempool probe,
not the remembered counter, decides which slots are occupied. A payment
still waiting in the pool must never have its number reused (#3495).

Harness mirrors the #4435 sibling (real ``Signer`` + scripted stub chain):
the account read, the health read, the POST outcomes and — new — the
mempool listing are all scripted per test.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from aitbc_ops_signer.config import Config
from aitbc_ops_signer.signer import Signer

import aitbc_ops_signer.signer as signer_mod
from aitbc.exceptions import AmbiguousRequestError

PAYEE = "0xEB29516824E95AdFFeEdfc914941F0fbEd0bB1a4"
SENDER = "0x" + "11" * 20
VALID_HASH = "0x" + "ab" * 32


class _FakeHTTP:
    """Stub chain: scripted confirmed nonce, scripted mempool occupants,
    scripted post outcomes per call."""

    def __init__(
        self,
        post_outcomes: list | None = None,
        *,
        sealed_nonce: int = 4,
        mempool_nonces: list[int] | None = None,
        mempool_error: BaseException | None = None,
    ) -> None:
        self.posts: list[dict] = []
        self._outcomes = list(post_outcomes or [])
        self._sealed = sealed_nonce
        self._pool = list(mempool_nonces or [])
        self._mempool_error = mempool_error

    def get(self, path: str):
        parsed = urlparse(path)
        if parsed.path == "/health":
            return {"supported_chains": ["test-chain"]}
        if parsed.path.startswith("/rpc/account/"):
            return {"nonce": self._sealed}
        if parsed.path == "/rpc/mempool":
            if self._mempool_error is not None:
                raise self._mempool_error
            qs = parse_qs(parsed.query)
            sender = (qs.get("sender") or [""])[0].lower()
            txs = [
                {"from": SENDER if not sender or sender == SENDER.lower() else "0x" + "99" * 20, "nonce": n}
                for n in self._pool
            ]
            return {"transactions": txs, "nonce_view_complete": True}
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path: str, json: dict | None = None):
        assert path == "/rpc/transaction"
        self.posts.append(json or {})
        outcome = self._outcomes.pop(0) if self._outcomes else {"transaction_hash": VALID_HASH}
        if isinstance(outcome, BaseException):
            raise outcome
        # production-faithful pool dynamics: an accepted tx occupies its
        # slot in the pool until the test seals or evicts it.
        nonce = (json or {}).get("nonce")
        if isinstance(nonce, int) and nonce not in self._pool:
            self._pool.append(nonce)
        return outcome


def _signer(cfg: Config, http: _FakeHTTP, monkeypatch: pytest.MonkeyPatch) -> Signer:
    monkeypatch.setattr(signer_mod, "_credential_password", lambda _p: "pw")
    monkeypatch.setattr(signer_mod, "_load_wallet", lambda _p, _pw: {"address": SENDER})
    monkeypatch.setattr(signer_mod, "_private_key", lambda _w: object())
    monkeypatch.setattr(signer_mod, "sign_transaction", lambda tx, _k: tx)
    return Signer(cfg, http_factory=lambda: http)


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


def test_p1_dropped_payment_slot_is_reused(cfg, monkeypatch):
    """Bold case 1: the first payment is accepted at nonce 4, then refused
    at apply — the pool carries nothing, the chain's confirmed nonce is
    still 4. The next payment must sign at 4 again and everything seals
    without a restart. Pre-fix: the counter ratchets 5, 6, … and nothing
    can ever seal."""
    http = _FakeHTTP(sealed_nonce=4, mempool_nonces=[])
    signer = _signer(cfg, http, monkeypatch)
    signer.sign_and_send(to=PAYEE, amount_units=100)  # accepted at 4 — then refused at apply:
    http._pool.clear()  # evicted without a trace, sealed nonce still 4
    signer.sign_and_send(to=PAYEE, amount_units=200)
    nonces = [p["nonce"] for p in http.posts]
    assert nonces[1] == 4, f"the hole at 4 must be reused once the pool is provably empty — got {nonces}"
    # the refilled payment seals: the chain advances exactly as it would live
    http._sealed = 5
    http._pool.clear()
    signer.sign_and_send(to=PAYEE, amount_units=300)
    nonces = [p["nonce"] for p in http.posts]
    assert nonces[2] == 5, f"after the refill seals, the next slot is 5 — got {nonces}"


def test_p2_lost_answer_node_never_got_it_slot_reused(cfg, monkeypatch):
    """Bold case 2: the answer to the first payment is lost and the node
    never got it — the slot was never offered. The next payment must use
    number 4 again. Pre-fix the ambiguous-submit counter-keep signs 5+."""
    http = _FakeHTTP(
        post_outcomes=[AmbiguousRequestError("read timed out")],
        sealed_nonce=4,
        mempool_nonces=[],
    )
    signer = _signer(cfg, http, monkeypatch)
    with pytest.raises(AmbiguousRequestError):
        signer.sign_and_send(to=PAYEE, amount_units=100)
    signer.sign_and_send(to=PAYEE, amount_units=200)
    nonces = [p["nonce"] for p in http.posts]
    assert nonces[1] == 4, f"the node never got nonce 4 — reusing it is the only sealable shape — got {nonces}"


def test_p3_waiting_payment_never_reused(cfg, monkeypatch):
    """#3495 control: the first payment is still WAITING in the pool at
    nonce 4 — its slot is occupied, the next payment must sign at 5,
    never reuse 4. Green pre- and post-fix."""
    http = _FakeHTTP(sealed_nonce=4, mempool_nonces=[])
    signer = _signer(cfg, http, monkeypatch)
    signer.sign_and_send(to=PAYEE, amount_units=100)  # slot 4 — stays waiting, never seals
    signer.sign_and_send(to=PAYEE, amount_units=200)
    nonces = [p["nonce"] for p in http.posts]
    assert nonces == [4, 5], f"a waiting payment's slot is occupied — got {nonces}"


def test_p4_hole_below_a_waiting_entry_filled(cfg, monkeypatch):
    """The #5136 compound shape: payment B signed at 5 while payment A was
    still waiting at 4; then A is evicted — a hole at 4 below the waiting
    5. The next signature must fill the hole — the only slot that can seal
    in order — never ratchet past the waiting entry (pre-fix: 6)."""
    http = _FakeHTTP(sealed_nonce=4, mempool_nonces=[])
    signer = _signer(cfg, http, monkeypatch)
    signer.sign_and_send(to=PAYEE, amount_units=100)  # slot 4, waiting in pool
    signer.sign_and_send(to=PAYEE, amount_units=200)  # slot 5, waiting in pool
    assert [p["nonce"] for p in http.posts] == [4, 5], "premise: two payments in flight"
    http._pool.remove(4)  # A evicted — hole at 4, B still waiting at 5
    signer.sign_and_send(to=PAYEE, amount_units=300)
    assert http.posts[2]["nonce"] == 4, (
        f"the hole at 4 is the only immediately-sealable slot — got {[p['nonce'] for p in http.posts]}"
    )


def test_p5_probe_failure_never_reuses_a_slot(cfg, monkeypatch):
    """Control: an unreadable mempool must never reuse a slot this process
    advanced past — degrade to the remembered counter (today's exact
    behavior), never to the bare sealed nonce. Green pre- and post-fix."""
    http = _FakeHTTP(sealed_nonce=4, mempool_nonces=[4], mempool_error=ValueError("pool down"))
    signer = _signer(cfg, http, monkeypatch)
    signer.sign_and_send(to=PAYEE, amount_units=100)  # nonce 4, counter advances to 5
    signer.sign_and_send(to=PAYEE, amount_units=200)
    nonces = [p["nonce"] for p in http.posts]
    assert nonces == [4, 5], f"a probe miss must degrade conservative, never reuse — got {nonces}"
