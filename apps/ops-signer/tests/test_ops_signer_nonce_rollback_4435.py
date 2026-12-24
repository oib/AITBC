"""#4435 pins — _next_nonce rolls back on a definite refusal.

A refused or failed send used to keep the advanced ``_next_nonce``: the
next payment signed past a gap, was admitted (lookahead +16) and reported
``signed`` with a hash, yet could never seal until restart. Only an
AmbiguousRequestError may keep the counter advanced — the slot might be
taken. Every definite failure (node 4xx, pre-send NetworkError) must
restore the previous value so the next send reuses the nonce.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from aitbc_ops_signer.config import Config
from aitbc_ops_signer.signer import Signer, SubmissionRejected

import aitbc_ops_signer.signer as signer_mod
from aitbc.exceptions import AmbiguousRequestError, NetworkError

PAYEE = "0xEB29516824E95AdFFeEdfc914941F0fbEd0bB1a4"
VALID_HASH = "0x" + "ab" * 32


class _FakeHTTP:
    """Confirmed nonce pinned at 7; scripted post outcomes per call."""

    def __init__(self, post_outcomes: list | None = None) -> None:
        self.posts: list[dict] = []
        self._outcomes = list(post_outcomes or [])
        self._pool: list[int] = []

    def get(self, path: str):
        if path == "/health":
            return {"supported_chains": ["test-chain"]}
        if path.startswith("/rpc/account/"):
            return {"nonce": 7}
        if path.startswith("/rpc/mempool"):
            # #5222: model the pool the probe reads — accepted posts occupy
            # their slot, a pre-send failure (or a refusal) never does.
            # The ambiguous case keeps its occupant: the timeout happened
            # after acceptance, so the tx IS waiting — exactly the shape
            # the pin's kept-advance assertion means.
            return {
                "transactions": [{"from": "0x" + "11" * 20, "nonce": n} for n in self._pool],
                "nonce_view_complete": True,
            }
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path: str, json: dict | None = None):
        assert path == "/rpc/transaction"
        self.posts.append(json or {})
        outcome = self._outcomes.pop(0) if self._outcomes else {"transaction_hash": VALID_HASH}
        if isinstance(outcome, BaseException):
            if isinstance(outcome, AmbiguousRequestError):
                # answer lost AFTER acceptance — the slot is occupied
                nonce = (json or {}).get("nonce")
                if isinstance(nonce, int):
                    self._pool.append(nonce)
            raise outcome
        nonce = (json or {}).get("nonce")
        if isinstance(nonce, int):
            self._pool.append(nonce)
        return outcome


def _wrapped_4xx(status: int) -> NetworkError:
    inner = Exception("node said no")
    inner.response = SimpleNamespace(status_code=status)  # type: ignore[attr-defined]
    exc = NetworkError("POST request failed")
    exc.__cause__ = inner
    return exc


def _signer(cfg: Config, http: _FakeHTTP, monkeypatch: pytest.MonkeyPatch) -> Signer:
    monkeypatch.setattr(signer_mod, "_credential_password", lambda _p: "pw")
    monkeypatch.setattr(signer_mod, "_load_wallet", lambda _p, _pw: {"address": "0x" + "11" * 20})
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


def test_refused_send_rolls_back_nonce(cfg, monkeypatch):
    """4xx refusal at nonce 7 -> the next send reuses 7, not 8."""
    http = _FakeHTTP(post_outcomes=[_wrapped_4xx(400)])
    signer = _signer(cfg, http, monkeypatch)
    with pytest.raises(SubmissionRejected):
        signer.sign_and_send(to=PAYEE, amount_units=100)
    signer.sign_and_send(to=PAYEE, amount_units=200)
    assert [p["nonce"] for p in http.posts] == [7, 7]


def test_definite_network_error_rolls_back_nonce(cfg, monkeypatch):
    """A pre-send transport failure never offered the slot -> rollback."""
    http = _FakeHTTP(post_outcomes=[NetworkError("connection refused")])
    signer = _signer(cfg, http, monkeypatch)
    with pytest.raises(NetworkError):
        signer.sign_and_send(to=PAYEE, amount_units=100)
    signer.sign_and_send(to=PAYEE, amount_units=200)
    assert [p["nonce"] for p in http.posts] == [7, 7]


def test_ambiguous_submit_keeps_nonce_advanced(cfg, monkeypatch):
    """Post-send timeout: the slot may be taken -> next send takes 8."""
    http = _FakeHTTP(post_outcomes=[AmbiguousRequestError("read timed out")])
    signer = _signer(cfg, http, monkeypatch)
    with pytest.raises(AmbiguousRequestError):
        signer.sign_and_send(to=PAYEE, amount_units=100)
    signer.sign_and_send(to=PAYEE, amount_units=200)
    assert [p["nonce"] for p in http.posts] == [7, 8]


def test_signing_failure_never_takes_a_nonce(cfg, monkeypatch):
    """A failure before the POST must not advance the counter at all."""
    http = _FakeHTTP()
    signer = _signer(cfg, http, monkeypatch)

    def _boom(tx, _k):
        raise ValueError("bad key")

    monkeypatch.setattr(signer_mod, "sign_transaction", _boom)
    with pytest.raises(ValueError):
        signer.sign_and_send(to=PAYEE, amount_units=100)
    monkeypatch.setattr(signer_mod, "sign_transaction", lambda tx, _k: tx)
    signer.sign_and_send(to=PAYEE, amount_units=200)
    assert [p["nonce"] for p in http.posts] == [7]
