"""Nonce-gap queue warning pins (#4967 arm D — operator ruling A+D).

The S99 wedge was invisible: sends reported success while their nonces
queued behind an apply-rejected entry that never consumed its slot. Arm D
is the client-only visibility half — ``pending_nonce_floor`` warns when the
chosen nonce lands above the sealed nonce, and ``transactions send``'s
batch-aware resolver warns only when pending slots outnumber the batch's
own earlier entries (pre-existing, possibly dead, queue-ahead).
"""

from unittest.mock import patch


from aitbc_cli.utils.nonce import pending_nonce_floor, warn_nonce_queue

SENDER = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"
OTHER = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"


def _pending_tx(frm, nonce):
    return {"from": frm, "to": OTHER, "amount": 1, "fee": 1, "nonce": nonce, "type": "TRANSFER"}


def _endpoint_client(account_nonce, mempool_txs):
    """Fake AITBCHTTPClient: /rpc/account* → nonce, /rpc/mempool* → txs."""

    class _C:
        def __init__(self, base_url="", **kw):
            self.base_url = base_url

        def get(self, endpoint, **kw):
            if endpoint.startswith("/rpc/mempool"):
                return {"success": True, "transactions": list(mempool_txs), "count": len(mempool_txs)}
            if endpoint.startswith("/rpc/account"):
                return {"nonce": account_nonce}
            return {}

        def post(self, endpoint, json=None, **kw):
            return {"transaction_hash": "0xhash"}

    return _C


def _err(capsys):
    out = capsys.readouterr()
    return out.out + out.err


# ------------------------------------------------------- pending_nonce_floor


def test_floor_warns_when_queued_behind_pending(capsys):
    """sealed=5, pending at 5 and 6 → floor 7: the send queues behind two
    earlier slots — the #4967 warning must name the depth and the recourse."""
    client = _endpoint_client(5, [_pending_tx(SENDER, 5), _pending_tx(SENDER, 6)])()
    floor = pending_nonce_floor(client, SENDER, 5, "ait-test")
    assert floor == 7
    err = _err(capsys)
    assert "next nonce 7" in err
    assert "2 earlier nonce slot(s) still pending" in err
    assert "sealed nonce 5" in err
    assert "transactions pending" in err
    # #4994: the ruling-mandated framing is recoverability-centered —
    # "queued behind an unfilled gap — may sit until refill". The forbidden
    # overstatements ("deadlock", "stalls ... silently") must never return.
    assert "unfilled gap" in err
    assert "may sit" in err
    assert "silently" not in err
    assert "deadlock" not in err


def test_floor_silent_when_sealed_is_next(capsys):
    """Empty mempool for the sender → floor == sealed → no queue, no warning."""
    client = _endpoint_client(5, [])()
    assert pending_nonce_floor(client, SENDER, 5, "ait-test") == 5
    assert _err(capsys) == ""


def test_floor_silent_on_probe_failure(capsys):
    """Unreadable mempool → floor None; callers own the fallback warning."""

    class _NoMempool:
        def get(self, endpoint, **kw):
            from aitbc.exceptions import NetworkError

            raise NetworkError("mempool unreachable")

    assert pending_nonce_floor(_NoMempool(), SENDER, 5, "ait-test") is None
    assert _err(capsys) == ""


def test_floor_warn_queued_opt_out(capsys):
    """Batch-aware callers suppress the floor-internal warning and decide
    selectively — the probe itself must stay silent."""
    client = _endpoint_client(5, [_pending_tx(SENDER, 5)])()
    assert pending_nonce_floor(client, SENDER, 5, "ait-test", warn_queued=False) == 6
    assert _err(capsys) == ""


def test_floor_ignores_other_senders_pending(capsys):
    """Pending entries for a different sender never occupy this sender's
    slots — no warning."""
    client = _endpoint_client(5, [_pending_tx(OTHER, 5), _pending_tx(OTHER, 6)])()
    assert pending_nonce_floor(client, SENDER, 5, "ait-test") == 5
    assert _err(capsys) == ""


# ------------------------------------------------- transactions send resolver


def _resolve(fake_client, offset=0):
    from aitbc_cli.commands import transactions as tx_mod

    with patch("aitbc_cli.commands.transactions.AITBCHTTPClient", fake_client):
        return tx_mod._resolve_next_nonce("http://node:8202", SENDER, "ait-test", nonce_offset=offset)


def test_tx_resolve_warns_on_preexisting_queue(capsys, monkeypatch):
    """sealed=5 with pending 5,6 and no batch offset → floor 7 warns: two
    pre-existing slots ahead."""
    monkeypatch.delenv("CHAIN_ID", raising=False)
    fake = _endpoint_client(5, [_pending_tx(SENDER, 5), _pending_tx(SENDER, 6)])
    assert _resolve(fake) == 7
    err = _err(capsys)
    assert "next nonce 7" in err
    assert "2 earlier nonce slot(s) still pending" in err


def test_tx_resolve_silent_for_own_batch_queue(capsys, monkeypatch):
    """Batch spam guard: entry 2 sees entry 1 pending — one queued slot,
    offset 1 covers it → no warning. The batch's own queue-ahead is
    expected, not the #4967 signal."""
    monkeypatch.delenv("CHAIN_ID", raising=False)
    fake = _endpoint_client(5, [_pending_tx(SENDER, 5)])
    assert _resolve(fake, offset=1) == 6
    assert _err(capsys) == ""


def test_tx_resolve_warns_when_queue_outnumbers_batch(capsys, monkeypatch):
    """Pre-existing pending PLUS one batch-earlier entry: floor-sealed=3,
    offset=1 → still warns — two slots are not the batch's own."""
    monkeypatch.delenv("CHAIN_ID", raising=False)
    fake = _endpoint_client(5, [_pending_tx(SENDER, 5), _pending_tx(SENDER, 6), _pending_tx(SENDER, 7)])
    assert _resolve(fake, offset=1) == 8
    err = _err(capsys)
    assert "next nonce 8" in err
    assert "3 earlier nonce slot(s) still pending" in err


def test_tx_resolve_silent_when_floor_is_sealed(capsys, monkeypatch):
    monkeypatch.delenv("CHAIN_ID", raising=False)
    fake = _endpoint_client(5, [])
    assert _resolve(fake) == 5
    assert _err(capsys) == ""


# ------------------------------------------------------------- warn helper


def test_warn_nonce_queue_message_shape(capsys):
    warn_nonce_queue(SENDER, 331, 334)
    err = _err(capsys)
    assert "next nonce 334" in err
    assert "3 earlier nonce slot(s) still pending" in err
    assert "sealed nonce 331" in err
    assert "#4967" in err
