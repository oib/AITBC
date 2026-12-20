"""CLI-EXCHANGE-CANCEL-FOREIGN-1 (#4906): cancel refuses non-owner wallets.

A cancel signed by a wallet that does not own the order still seals and
confirms, but the read model honours only cancels whose tx sender matches
the order row's sender (#2501) — the CLI used to pay the fee and print
'cancelled successfully' while the order stayed open. ``cancel`` now
verifies ownership via /rpc/transactions before signing.
"""

from typing import cast

from aitbc.exceptions import NetworkError
from aitbc_cli.utils.http_client import AITBCHTTPClient

from aitbc_cli.commands.exchange_island import _order_owner_address, _verify_cancel_ownership

OWNER = "0x" + "ab" * 20
OTHER = "0x" + "cd" * 20
ORDER = "exchange_buy_4906"


def _order_row(sender=OWNER, status="open", user_id=None):
    return {
        "transaction_id": "tx_order_1",
        "tx_hash": "0xorder",
        "type": "transaction",
        "status": "confirmed",
        "block_height": 42,
        "sender": sender,
        "payload": {
            "action": "buy",
            "order_id": ORDER,
            "user_id": user_id if user_id is not None else sender,
            "pair": "AIT/ETH",
            "side": "buy",
            "amount": "10",
            "status": status,
        },
    }


class _FakeClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def get_json(self, path, params=None):
        self.calls.append((path, params))
        if isinstance(self.rows, Exception):
            raise self.rows
        return list(self.rows)


def test_owner_cancel_passes():
    client = _FakeClient([_order_row()])
    assert _verify_cancel_ownership(cast(AITBCHTTPClient, client), "isl", ORDER, OWNER) is None
    _path, params = client.calls[0]
    assert params["order_id"] == ORDER
    assert params["transaction_type"] == "EXCHANGE"
    assert params["island_id"] == "isl"


def test_non_owner_cancel_refused():
    client = _FakeClient([_order_row(sender=OWNER)])
    err = _verify_cancel_ownership(cast(AITBCHTTPClient, client), "isl", ORDER, OTHER)
    assert err is not None
    assert "owned by a different wallet" in err
    assert OTHER not in err.split("owned by")[1].split("cannot")[0] or OWNER[:10] in err


def test_already_cancelled_order_reports_not_open():
    cancel_row = {
        "transaction_id": "tx_cancel_1",
        "tx_hash": "0xcancel",
        "type": "transaction",
        "status": "confirmed",
        "block_height": 43,
        "sender": OWNER,
        "payload": {"action": "cancel", "order_id": ORDER, "user_id": OWNER, "status": "cancelled"},
    }
    client = _FakeClient([_order_row(), cancel_row])
    err = _verify_cancel_ownership(cast(AITBCHTTPClient, client), "isl", ORDER, OWNER)
    assert err is not None and "not open" in err


def test_foreign_cancel_does_not_close_order_for_owner_check():
    """A previously sealed *foreign* cancel must not make the order look
    cancelled — _apply_cancels only honours sender-bound cancels (#2501)."""
    foreign_cancel = {
        "transaction_id": "tx_cancel_foreign",
        "tx_hash": "0xcancelf",
        "type": "transaction",
        "status": "confirmed",
        "block_height": 43,
        "sender": OTHER,
        "payload": {"action": "cancel", "order_id": ORDER, "user_id": OTHER, "status": "cancelled"},
    }
    client = _FakeClient([_order_row(sender=OWNER), foreign_cancel])
    assert _verify_cancel_ownership(cast(AITBCHTTPClient, client), "isl", ORDER, OWNER) is None
    err = _verify_cancel_ownership(cast(AITBCHTTPClient, client), "isl", ORDER, "0x" + "ef" * 20)
    assert err is not None and "different wallet" in err


def test_rpc_failure_refuses_instead_of_submitting():
    client = _FakeClient(NetworkError("boom"))
    err = _verify_cancel_ownership(cast(AITBCHTTPClient, client), "isl", ORDER, OWNER)
    assert err is not None and "Could not verify ownership" in err


def test_unknown_order_refused():
    client = _FakeClient([])
    err = _verify_cancel_ownership(cast(AITBCHTTPClient, client), "isl", ORDER, OWNER)
    assert err is not None and "not open" in err


def test_unsealed_rows_ignored():
    row = _order_row()
    row["status"] = "pending"
    row["block_height"] = None
    client = _FakeClient([row])
    err = _verify_cancel_ownership(cast(AITBCHTTPClient, client), "isl", ORDER, OWNER)
    assert err is not None and "not open" in err


def test_owner_fallback_to_payload_user_id_without_sender():
    row = _order_row(sender="", user_id=OWNER)
    row["sender"] = None
    client = _FakeClient([row])
    assert _verify_cancel_ownership(cast(AITBCHTTPClient, client), "isl", ORDER, OWNER) is None
    assert _order_owner_address(row) == OWNER.lower()
