"""#3495 pins — nonce serialization and node-4xx refusal mapping.

- ``sign_and_send`` is serialized and tracks the next nonce locally:
  ``max(confirmed account nonce, last used + 1)`` — a second payment
  while the first is still pending no longer reuses its slot.
- A node HTTP 4xx on the transaction POST maps to ``SubmissionRejected``
  (an actionable refusal), while non-4xx failures propagate unchanged.
- ``handle_request`` answers ``refused``/``node_rejected`` for it and
  releases the cap reservation.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from aitbc_ops_signer.config import Config
from aitbc_ops_signer.ledger import DailyLedger
from aitbc_ops_signer.server import handle_request
from aitbc_ops_signer.signer import Signer, SubmissionRejected

import aitbc_ops_signer.signer as signer_mod
from aitbc.exceptions import NetworkError

PAYEE = "0xEB29516824E95AdFFeEdfc914941F0fbEd0bB1a4"
VALID_HASH = "0x" + "ab" * 32


class _FakeHTTP:
    """Confirmed nonce pinned at 7 — the pending-tx scenario.

    #5222: models the mempool the probe reads — an accepted post occupies
    its slot (the exact production shape these pins mean: the first tx IS
    waiting in the pool while the second signs)."""

    def __init__(self, post_exc: BaseException | None = None) -> None:
        self.posts: list[dict] = []
        self.post_exc = post_exc
        self._pool: list[int] = []

    def get(self, path: str):
        if path == "/health":
            return {"supported_chains": ["test-chain"]}
        if path.startswith("/rpc/account/"):
            return {"nonce": 7}
        if path.startswith("/rpc/mempool"):
            return {
                "transactions": [{"from": "0x" + "11" * 20, "nonce": n} for n in self._pool],
                "nonce_view_complete": True,
            }
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path: str, json: dict | None = None):
        assert path == "/rpc/transaction"
        self.posts.append(json or {})
        if self.post_exc is not None:
            raise self.post_exc
        nonce = (json or {}).get("nonce")
        if isinstance(nonce, int) and nonce not in self._pool:
            self._pool.append(nonce)
        return {"transaction_hash": VALID_HASH}


def _real_signer(cfg: Config, http: _FakeHTTP, monkeypatch: pytest.MonkeyPatch) -> Signer:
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


def test_second_payment_uses_next_nonce_while_first_pending(cfg, monkeypatch):
    """Confirmed nonce stays 7 (first tx unconfirmed): the second send
    must take nonce 8, not reuse slot 7."""
    http = _FakeHTTP()
    signer = _real_signer(cfg, http, monkeypatch)
    signer.sign_and_send(to=PAYEE, amount_units=100)
    signer.sign_and_send(to=PAYEE, amount_units=200)
    assert [p["nonce"] for p in http.posts] == [7, 8]


def test_concurrent_sends_get_distinct_serialized_nonces(cfg, monkeypatch):
    http = _FakeHTTP()
    signer = _real_signer(cfg, http, monkeypatch)
    errors: list[BaseException] = []

    def go() -> None:
        try:
            signer.sign_and_send(to=PAYEE, amount_units=100)
        # collect for assertion
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=go) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert sorted(p["nonce"] for p in http.posts) == [7, 8, 9]


def _wrapped_4xx(status: int) -> NetworkError:
    inner = Exception("node said no")
    inner.response = SimpleNamespace(status_code=status)  # type: ignore[attr-defined]
    exc = NetworkError("POST request failed")
    exc.__cause__ = inner  # mirrors the client's `raise NetworkError(...) from e`
    return exc


def test_node_4xx_maps_to_submission_rejected(cfg, monkeypatch):
    http = _FakeHTTP(post_exc=_wrapped_4xx(400))
    signer = _real_signer(cfg, http, monkeypatch)
    with pytest.raises(SubmissionRejected):
        signer.sign_and_send(to=PAYEE, amount_units=100)


def test_node_5xx_is_not_a_definitive_rejection(cfg, monkeypatch):
    """A 5xx may have committed — it must NOT become SubmissionRejected."""
    http = _FakeHTTP(post_exc=_wrapped_4xx(500))
    signer = _real_signer(cfg, http, monkeypatch)
    with pytest.raises(NetworkError) as ei:
        signer.sign_and_send(to=PAYEE, amount_units=100)
    assert not isinstance(ei.value, SubmissionRejected)


def test_node_rejected_is_actionable_refusal_and_releases_cap(cfg, monkeypatch):
    class _RejectingSigner:
        def sign_and_send(self, *, to: str, amount_units: int) -> str:
            raise SubmissionRejected("node refused transaction (HTTP 400)")

    ledger = DailyLedger(cfg.ledger_path)
    reply = handle_request(
        {"op": "sign_payment", "to": PAYEE, "amount_units": 100, "memo": "S-10"},
        config=cfg,
        ledger=ledger,
        signer=_RejectingSigner(),  # type: ignore[arg-type]
        peer=(1234, 1001, 4242),
        peer_gid=4242,
    )
    assert reply == {"ok": False, "result": "refused", "reason": "node_rejected"}
    # definite refusal -> the cap reservation was released, nothing spent
    assert ledger.spent_last_24h() == 0
    audit = Path(cfg.audit_path).read_text()
    assert "result=refused" in audit and "reason=node_rejected" in audit
